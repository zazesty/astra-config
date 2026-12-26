#!/usr/bin/env python3
"""fv_upstream_pr.py — Automated, hands-off upstream verify-rust-std PR pipeline.

Subcommands:
  audit      Sync fork/mirror metadata and print ranked eligible batches from ledger.jsonl
  stage      Compose the top eligible batch onto a local branch off upstream/main
  reconcile  Reconcile open/merged/closed PRs by zazesty, auto-rebase dirty branches, email alerts
  run        Full cycle: sync -> reconcile -> audit -> compose -> optional VM verify -> open PRs
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import verify_gate  # noqa: E402

UPSTREAM_REPO = "model-checking/verify-rust-std"
FORK_OWNER = "zazesty"
FORK_REPO = f"{FORK_OWNER}/verify-rust-std"
DEFAULT_COMPANION = Path("/root/rust-std-kani-proofs")
DEFAULT_MIRROR = Path("/var/lib/fv-upstream/verify-rust-std")
DEFAULT_STATE_DIR = Path("/root/.local/state/fv-nightly")
DEFAULT_GITHUB_ENV = Path("/root/.local/state/oma-nightly/github.env")
LOCK_FILE = Path("/run/lock/fv-nightly.lock")
NOTIFY_EMAIL_SH = Path("/root/astra-config/scripts/notify-email.sh")
VM_NAME = "lean-dev"
VM_RG = "RG-LEAN-DEV"
SSH_OPTS = ["-o", "ConnectTimeout=10", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=6"]

MOD_DECL_RE = re.compile(r"^(\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+)([A-Za-z_][A-Za-z0-9_]*)(\s*\{)", re.M)
ISSUE_REF_RE = re.compile(r"#(\d+)")
LICENSE_LINE = (
    "By submitting this pull request, I confirm that my contribution is made under "
    "the terms of the Apache 2.0 and MIT licenses."
)


def read_github_token(env_path: Path = DEFAULT_GITHUB_ENV) -> str:
    env_tok = os.environ.get("OMA_GITHUB_TOKEN", "").strip()
    if env_tok:
        return env_tok
    if not env_path.exists():
        return ""
    for line in env_path.read_text(encoding="utf-8").splitlines():
        if line.startswith("OMA_GITHUB_TOKEN="):
            return line.split("=", 1)[1].strip()
    return ""


def gh_request(
    method: str,
    path: str,
    token: str,
    payload: dict[str, Any] | None = None,
    timeout: int = 20,
) -> tuple[int, Any]:
    url = f"https://api.github.com{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "astra-fv-upstream-pr",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except Exception:
            body = {"message": raw[:400]}
        return exc.code, body


def gh_get_paginated(path: str, token: str, max_pages: int = 5) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    sep = "&" if "?" in path else "?"
    for page in range(1, max_pages + 1):
        st, data = gh_request("GET", f"{path}{sep}per_page=100&page={page}", token)
        if st != 200 or not isinstance(data, list):
            break
        results.extend(data)
        if len(data) < 100:
            break
    return results


def _git_with_token(args: list[str], token: str, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    askpass_path = None
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        if token:
            fd, askpass_path = tempfile.mkstemp(prefix="fv-askpass-")
            os.close(fd)
            ap = Path(askpass_path)
            ap.write_text(
                "#!/usr/bin/env bash\n"
                "case \"$1\" in\n"
                "  *Username*) printf 'x-access-token\\n' ;;\n"
                "  *) printf '%s\\n' \"$FV_GH_ASKPASS_TOKEN\" ;;\n"
                "esac\n",
                encoding="utf-8",
            )
            os.chmod(ap, 0o700)
            env["GIT_ASKPASS"] = str(ap)
            env["FV_GH_ASKPASS_TOKEN"] = token
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd) if cwd else None,
            env=env,
            capture_output=True,
            text=True,
            check=check,
        )
    finally:
        if askpass_path:
            Path(askpass_path).unlink(missing_ok=True)


def load_ledger(companion_dir: Path) -> list[dict[str, Any]]:
    ledger_path = companion_dir / "ledger.jsonl"
    if not ledger_path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in ledger_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def save_ledger(companion_dir: Path, rows: list[dict[str, Any]]) -> None:
    ledger_path = companion_dir / "ledger.jsonl"
    ledger_path.write_text(
        "".join(json.dumps(r) + "\n" for r in rows),
        encoding="utf-8",
    )


def update_ledger_rows(
    companion_dir: Path,
    harness_names: set[str],
    updates: dict[str, Any],
) -> int:
    rows = load_ledger(companion_dir)
    changed = 0
    for row in rows:
        if str(row.get("harness_name", "")) in harness_names:
            for k, v in updates.items():
                if row.get(k) != v:
                    row[k] = v
                    changed += 1
    if changed:
        save_ledger(companion_dir, rows)
    return changed


def commit_and_push_companion(companion_dir: Path, message: str, token: str) -> None:
    subprocess.run(["git", "-C", str(companion_dir), "add", "ledger.jsonl"], check=False)
    diff = subprocess.run(["git", "-C", str(companion_dir), "diff", "--cached", "--quiet"], check=False)
    if diff.returncode != 0:
        subprocess.run(["git", "-C", str(companion_dir), "commit", "-m", message], check=False)
        if token:
            _git_with_token(["-C", str(companion_dir), "push", "origin", "main"], token, check=False)


def ensure_fork_and_sync(mirror_dir: Path, token: str) -> dict[str, Any]:
    if not token:
        raise RuntimeError("missing OMA_GITHUB_TOKEN")

    st, _ = gh_request("GET", f"/repos/{FORK_REPO}", token)
    created_fork = False
    if st == 404:
        st_c, body_c = gh_request("POST", f"/repos/{UPSTREAM_REPO}/forks", token, payload={})
        if st_c not in (200, 201, 202):
            raise RuntimeError(f"failed to create fork {FORK_REPO}: HTTP {st_c} {body_c}")
        created_fork = True
        for _ in range(20):
            time.sleep(3)
            st_poll, _ = gh_request("GET", f"/repos/{FORK_REPO}", token)
            if st_poll == 200:
                break
        else:
            raise RuntimeError(f"fork {FORK_REPO} did not become ready in 60s")
    elif st != 200:
        raise RuntimeError(f"unexpected status checking fork {FORK_REPO}: HTTP {st}")

    gh_request("POST", f"/repos/{FORK_REPO}/merge-upstream", token, payload={"branch": "main"})

    mirror_dir.parent.mkdir(parents=True, exist_ok=True)
    if not (mirror_dir / ".git").exists():
        _git_with_token(
            [
                "clone",
                "--depth",
                "1",
                f"https://github.com/{UPSTREAM_REPO}.git",
                str(mirror_dir),
            ],
            token,
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(mirror_dir), "remote", "rename", "origin", "upstream"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(mirror_dir), "remote", "add", "origin", f"https://github.com/{FORK_REPO}.git"],
            check=True,
        )
    else:
        remotes = subprocess.run(
            ["git", "-C", str(mirror_dir), "remote"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
        if "upstream" not in remotes:
            subprocess.run(
                ["git", "-C", str(mirror_dir), "remote", "add", "upstream", f"https://github.com/{UPSTREAM_REPO}.git"],
                check=True,
            )
        if "origin" not in remotes:
            subprocess.run(
                ["git", "-C", str(mirror_dir), "remote", "add", "origin", f"https://github.com/{FORK_REPO}.git"],
                check=True,
            )

    _git_with_token(["-C", str(mirror_dir), "fetch", "--depth", "1", "upstream", "main"], token, check=True)
    upstream_head = subprocess.run(
        ["git", "-C", str(mirror_dir), "rev-parse", "upstream/main"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return {"fork": FORK_REPO, "created_fork": created_fork, "upstream_main": upstream_head}


def _find_existing_harnesses_in_tree(mirror_dir: Path) -> set[str]:
    lib_dir = mirror_dir / "library"
    if not lib_dir.exists():
        return set()
    proc = subprocess.run(
        ["grep", "-rhoE", r"\bfn\s+([A-Za-z0-9_]+)\s*\(", str(lib_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    found: set[str] = set()
    for line in proc.stdout.splitlines():
        m = re.search(r"\bfn\s+([A-Za-z0-9_]+)\s*\(", line)
        if m:
            found.add(m.group(1))
    return found


def filter_and_rank_batches(
    rows: list[dict[str, Any]],
    companion_dir: Path,
    issues_by_num: dict[str, dict[str, Any]],
    open_prs: list[dict[str, Any]],
    existing_in_main: set[str],
    max_harnesses_per_pr: int = 15,
) -> dict[str, Any]:
    """Pure filtering & ranking logic (easy to unit-test without network)."""
    dedup: dict[str, dict[str, Any]] = {}
    for r in rows:
        name = str(r.get("harness_name") or "").strip()
        if name:
            dedup[name] = r

    competing_by_challenge: dict[str, list[int]] = {}
    my_open_prs: list[dict[str, Any]] = []
    for pr in open_prs:
        login = str((pr.get("user") or {}).get("login") or "")
        if login == FORK_OWNER:
            my_open_prs.append(pr)
            continue
        blob = f"{pr.get('title') or ''}\n{pr.get('body') or ''}"
        for ref in ISSUE_REF_RE.findall(blob):
            competing_by_challenge.setdefault(ref, []).append(int(pr.get("number") or 0))

    skipped: dict[str, int] = {
        "not_companion_only": 0,
        "issue_closed": 0,
        "issue_proposal_or_other": 0,
        "already_in_main": 0,
        "integrity_failed": 0,
        "missing_patch": 0,
    }
    eligible_by_challenge: dict[str, list[dict[str, Any]]] = {}

    for row in dedup.values():
        status = str(row.get("upstream_pr_status") or "companion_only")
        if status != "companion_only":
            skipped["not_companion_only"] += 1
            continue
        ch = str(row.get("challenge_issue") or "")
        iss = issues_by_num.get(ch)
        if iss:
            if iss.get("state") != "open":
                skipped["issue_closed"] += 1
                continue
            labels = {str(l.get("name") or "") for l in iss.get("labels", [])}
            if "Challenge Proposal" in labels and "Challenge" not in labels:
                skipped["issue_proposal_or_other"] += 1
                continue
            if labels and not ({"Challenge", "Maintenance"} & labels):
                skipped["issue_proposal_or_other"] += 1
                continue

        hname = str(row.get("harness_name") or "")
        if hname in existing_in_main:
            skipped["already_in_main"] += 1
            continue

        patch_path = companion_dir / str(row.get("patch_path") or "")
        if not patch_path.exists():
            skipped["missing_patch"] += 1
            continue
        diff_text = patch_path.read_text(encoding="utf-8")
        integrity = verify_gate.check_patch_integrity(diff_text)
        if not integrity["ok"]:
            skipped["integrity_failed"] += 1
            continue

        item = dict(row)
        item["files"] = integrity["files"]
        eligible_by_challenge.setdefault(ch, []).append(item)

    batches: list[dict[str, Any]] = []
    for ch, items in eligible_by_challenge.items():
        items_sorted = sorted(items, key=lambda r: (",".join(r.get("files", [])), str(r.get("harness_name", ""))))
        chunks = [
            items_sorted[i : i + max_harnesses_per_pr]
            for i in range(0, len(items_sorted), max_harnesses_per_pr)
        ]
        competing = sorted(set(competing_by_challenge.get(ch, [])))
        iss = issues_by_num.get(ch) or {}
        labels = [str(l.get("name") or "") for l in iss.get("labels", [])]
        for idx, chunk in enumerate(chunks, start=1):
            branch = f"fv/challenge-{ch}" if len(chunks) == 1 else f"fv/challenge-{ch}-b{idx}"
            files = sorted({f for r in chunk for f in r.get("files", [])})
            crates = sorted({str(r.get("crate") or "") for r in chunk if r.get("crate")})
            batches.append(
                {
                    "challenge_issue": ch,
                    "challenge_title": str(iss.get("title") or f"Challenge #{ch}"),
                    "labels": labels,
                    "batch_index": idx,
                    "batch_total": len(chunks),
                    "branch": branch,
                    "harnesses": chunk,
                    "harness_count": len(chunk),
                    "files": files,
                    "file_count": len(files),
                    "crates": crates,
                    "competing_open_prs": competing,
                }
            )

    batches.sort(
        key=lambda b: (
            len(b["competing_open_prs"]) > 0,
            len(b["competing_open_prs"]),
            b["file_count"],
            b["harness_count"],
            int(b["challenge_issue"]) if b["challenge_issue"].isdigit() else 999999,
            b["batch_index"],
        )
    )
    return {
        "eligible_batches": batches,
        "eligible_harness_total": sum(b["harness_count"] for b in batches),
        "my_open_prs": my_open_prs,
        "skipped": skipped,
    }


def audit_ledger(
    companion_dir: Path,
    mirror_dir: Path,
    token: str,
    max_harnesses_per_pr: int = 15,
) -> dict[str, Any]:
    rows = load_ledger(companion_dir)
    challenges = sorted({str(r.get("challenge_issue") or "") for r in rows if r.get("challenge_issue")})
    issues_by_num: dict[str, dict[str, Any]] = {}
    for ch in challenges:
        st, iss = gh_request("GET", f"/repos/{UPSTREAM_REPO}/issues/{ch}", token)
        if st == 200 and isinstance(iss, dict):
            issues_by_num[ch] = iss
    open_prs = gh_get_paginated(f"/repos/{UPSTREAM_REPO}/pulls?state=open", token)
    existing_in_main = _find_existing_harnesses_in_tree(mirror_dir)
    return filter_and_rank_batches(
        rows,
        companion_dir,
        issues_by_num,
        open_prs,
        existing_in_main,
        max_harnesses_per_pr=max_harnesses_per_pr,
    )


def _extract_added_blocks_by_file(diff_text: str) -> dict[str, list[str]]:
    """Parse a unified git diff and return added line blocks grouped by library/... path."""
    by_file: dict[str, list[str]] = {}
    cur_file: str | None = None
    cur_block: list[str] = []
    in_hunk = False

    def flush() -> None:
        nonlocal cur_block
        if cur_file and cur_block:
            by_file.setdefault(cur_file, []).append("\n".join(cur_block))
        cur_block = []

    for raw in diff_text.splitlines():
        if raw.startswith("+++ "):
            flush()
            target = raw[4:].strip()
            if target == "/dev/null":
                cur_file = None
            else:
                cur_file = target[2:] if target.startswith("b/") else target
            in_hunk = False
            continue
        if raw.startswith("--- ") or raw.startswith("diff --git") or raw.startswith("index "):
            flush()
            in_hunk = False
            continue
        if raw.startswith("@@ "):
            flush()
            in_hunk = True
            continue
        if not in_hunk or cur_file is None:
            continue
        if raw.startswith("+"):
            cur_block.append(raw[1:])
        else:
            flush()
    flush()
    return by_file


def _existing_mod_names(source_text: str) -> set[str]:
    return {m.group(2) for m in MOD_DECL_RE.finditer(source_text)}


def _rename_duplicate_mods(block: str, existing_mods: set[str], harness_name: str) -> tuple[str, set[str]]:
    new_mods: set[str] = set()

    def repl(match: re.Match[str]) -> str:
        prefix, name, suffix = match.group(1), match.group(2), match.group(3)
        if name in existing_mods or name in new_mods:
            candidate = f"verify_fv_{harness_name}"
            idx = 2
            while candidate in existing_mods or candidate in new_mods:
                candidate = f"verify_fv_{harness_name}_{idx}"
                idx += 1
            new_mods.add(candidate)
            return f"{prefix}{candidate}{suffix}"
        new_mods.add(name)
        return match.group(0)

    updated = MOD_DECL_RE.sub(repl, block)
    return updated, new_mods


def compose_batch(
    mirror_dir: Path,
    companion_dir: Path,
    batch: dict[str, Any],
    base_ref: str = "upstream/main",
) -> dict[str, Any]:
    """Compose a batch of proof patches onto a clean branch off base_ref."""
    branch = str(batch["branch"])
    subprocess.run(["git", "-C", str(mirror_dir), "checkout", "-B", branch, base_ref], check=True)
    subprocess.run(["git", "-C", str(mirror_dir), "reset", "--hard", base_ref], check=True)
    subprocess.run(["git", "-C", str(mirror_dir), "clean", "-fd", "library/"], check=True)

    included: list[dict[str, Any]] = []
    skipped_items: list[dict[str, str]] = []
    seen_mods_by_file: dict[str, set[str]] = {}

    for item in batch["harnesses"]:
        hname = str(item["harness_name"])
        patch_path = companion_dir / str(item["patch_path"])
        diff_text = patch_path.read_text(encoding="utf-8")
        integrity = verify_gate.check_patch_integrity(diff_text)
        if not integrity["ok"]:
            skipped_items.append({"harness_name": hname, "reason": "integrity_failed"})
            continue

        by_file = _extract_added_blocks_by_file(diff_text)
        if not by_file:
            skipped_items.append({"harness_name": hname, "reason": "no_added_blocks"})
            continue

        # Append standalone blocks cleanly to EOF (renaming colliding mod names).
        file_writes: list[tuple[Path, str, str]] = []
        ok_item = True
        for rel_path, blocks in by_file.items():
            fpath = mirror_dir / rel_path
            if not fpath.exists():
                skipped_items.append({"harness_name": hname, "reason": f"missing_file:{rel_path}"})
                ok_item = False
                break
            original = fpath.read_text(encoding="utf-8")
            known_mods = seen_mods_by_file.setdefault(rel_path, _existing_mod_names(original))
            appended_parts: list[str] = []
            for blk in blocks:
                renamed, added_mods = _rename_duplicate_mods(blk, known_mods, hname)
                known_mods.update(added_mods)
                appended_parts.append(renamed)
            addition = "\n\n".join(p.strip("\n") for p in appended_parts if p.strip())
            if addition:
                sep = "\n\n" if original and not original.endswith("\n\n") else ""
                if original.endswith("\n") and not original.endswith("\n\n"):
                    sep = "\n"
                updated = original + sep + addition + "\n"
                file_writes.append((fpath, rel_path, updated))

        if not ok_item or not file_writes:
            continue

        for fpath, _, updated in file_writes:
            fpath.write_text(updated, encoding="utf-8")
        included.append(item)

    if not included:
        return {"ok": False, "branch": branch, "included": [], "skipped": skipped_items, "error": "no harnesses composed"}

    diff_proc = subprocess.run(
        ["git", "-C", str(mirror_dir), "diff", "--", "library/"],
        capture_output=True,
        text=True,
        check=True,
    )
    final_integrity = verify_gate.check_patch_integrity(diff_proc.stdout)
    if not final_integrity["ok"]:
        return {
            "ok": False,
            "branch": branch,
            "included": included,
            "skipped": skipped_items,
            "error": "final integrity failed: " + "; ".join(final_integrity["errors"]),
        }

    subprocess.run(["git", "-C", str(mirror_dir), "add", "library/"], check=True)
    title = build_pr_title(batch, included)
    subprocess.run(["git", "-C", str(mirror_dir), "commit", "-m", title], check=True)
    return {
        "ok": True,
        "branch": branch,
        "included": included,
        "skipped": skipped_items,
        "diff": diff_proc.stdout,
        "commit": subprocess.run(
            ["git", "-C", str(mirror_dir), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip(),
    }


def build_pr_title(batch: dict[str, Any], included: list[dict[str, Any]]) -> str:
    ch = str(batch["challenge_issue"])
    crates = sorted({str(r.get("crate") or "") for r in included if r.get("crate")})
    crate_label = "/".join(crates) if crates else "std"
    count = len(included)
    labels = set(batch.get("labels", []))
    if "Maintenance" in labels and "Challenge" not in labels:
        return f"Kani proofs for {count} functions in {crate_label} (Part of #{ch})"
    return f"Challenge #{ch} (partial): Kani proofs for {count} unsafe functions in {crate_label}"


def build_pr_body(batch: dict[str, Any], included: list[dict[str, Any]]) -> str:
    ch = str(batch["challenge_issue"])
    lines = [
        f"Part of #{ch}",
        "",
        f"Adds {len(included)} Kani proof harness(es) for unsafe standard library functions.",
        "Each harness was mechanically verified with Kani (`KANI_JOBS=1`) and a negative-control check "
        "(injecting `kani::assert(false, ...)` caused verification to fail), with zero production code edits.",
        "",
        "### Harnesses",
        "",
        "| Crate::Fn | Harness | Kani (s) |",
        "|---|---|---|",
    ]
    for r in included:
        lines.append(
            f"| `{r.get('crate', '')}::{r.get('target_fn', '')}` | `{r.get('harness_name', '')}` | {r.get('kani_seconds', 0)} |"
        )
    lines.extend(
        [
            "",
            "### Disclosure & Methodology",
            "- Harnesses were drafted with AI assistance and validated through our automated anti-cheat gate, real Kani execution, and negative-control checks.",
            "",
            LICENSE_LINE,
        ]
    )
    return "\n".join(lines) + "\n"


def verify_branch_on_vm(
    mirror_dir: Path,
    included: list[dict[str, Any]],
    upstream_commit: str,
    harness_timeout_sec: int = 300,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Boot lean-dev, apply composed diff onto upstream_commit, verify each harness with Kani."""
    if not included:
        return [], []

    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK_FILE, "w", encoding="utf-8") as lock_fh:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("fv-nightly lock is held; deferring VM verification")

        diff_text = subprocess.run(
            ["git", "-C", str(mirror_dir), "diff", "upstream/main..HEAD", "--", "library/"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        tmp_patch = Path(tempfile.mkstemp(prefix="fv-upstream-", suffix=".diff")[1])
        tmp_patch.write_text(diff_text, encoding="utf-8")

        vm_started = False
        try:
            subprocess.run(
                ["az", "vm", "start", "--name", VM_NAME, "--resource-group", VM_RG],
                stdout=subprocess.DEVNULL,
                check=True,
            )
            vm_started = True
            for _ in range(24):
                p = subprocess.run(
                    ["ssh", "-o", "ConnectTimeout=5", "-o", "BatchMode=yes", VM_NAME, "true"],
                    capture_output=True,
                    check=False,
                )
                if p.returncode == 0:
                    break
                time.sleep(5)
            else:
                raise RuntimeError("SSH to lean-dev timed out after 120s")

            subprocess.run(["ssh", *SSH_OPTS, VM_NAME, "mkdir -p ~/fv-work"], check=True)
            subprocess.run(["scp", "-q", *SSH_OPTS, str(tmp_patch), f"{VM_NAME}:~/fv-work/upstream-batch.diff"], check=True)

            prep = f"""set -euo pipefail
export PATH="$HOME/.cargo/bin:$PATH"
cd ~/verify-rust-std
git reset --hard HEAD
git clean -fd library/
if [[ "$(git rev-parse HEAD)" != "{upstream_commit}" ]]; then
    git fetch --depth 1 origin "{upstream_commit}"
    git checkout "{upstream_commit}"
    git submodule update --init --recursive --depth 1 || true
fi
git apply --whitespace=nowarn ~/fv-work/upstream-batch.diff
"""
            subprocess.run(["ssh", *SSH_OPTS, VM_NAME, "bash", "-s"], input=prep, text=True, check=True)

            passed: list[dict[str, Any]] = []
            failed: list[dict[str, str]] = []
            for item in included:
                hname = str(item["harness_name"])
                rel_file = (item.get("files") or [""])[0]
                fqn = hname
                if rel_file and (mirror_dir / rel_file).is_file():
                    fqn = verify_gate._derive_kani_fqn(
                        rel_file,
                        (mirror_dir / rel_file).read_text(encoding="utf-8"),
                        hname,
                    )
                run_cmd = (
                    f'export PATH="$HOME/.cargo/bin:$PATH" KANI_JOBS=1; '
                    f"cd ~/verify-rust-std && timeout {harness_timeout_sec} "
                    f"bash scripts/run-kani.sh --path ~/verify-rust-std --kani-args "
                    f"--harness {fqn} --exact --jobs=1 --output-format=terse"
                )
                res = subprocess.run(
                    ["ssh", *SSH_OPTS, VM_NAME, run_cmd],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                out = (res.stdout or "") + "\n" + (res.stderr or "")
                if res.returncode == 0 and "VERIFICATION:- SUCCESSFUL" in out:
                    passed.append(item)
                else:
                    failed.append({"harness_name": hname, "reason": f"vm_kani_rc_{res.returncode}"})

            subprocess.run(
                ["ssh", *SSH_OPTS, VM_NAME, "cd ~/verify-rust-std && git reset --hard HEAD && git clean -fd library/"],
                check=False,
            )
            return passed, failed
        finally:
            tmp_patch.unlink(missing_ok=True)
            if vm_started:
                r = subprocess.run(
                    ["az", "vm", "deallocate", "--name", VM_NAME, "--resource-group", VM_RG],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
                if r.returncode != 0:
                    subprocess.run(
                        ["az", "vm", "deallocate", "--name", VM_NAME, "--resource-group", VM_RG, "--no-wait"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )


def send_alert_email(subject: str, body: str) -> None:
    if NOTIFY_EMAIL_SH.exists() and os.access(NOTIFY_EMAIL_SH, os.X_OK):
        subprocess.run([str(NOTIFY_EMAIL_SH), subject], input=body, text=True, check=False)


def compute_adaptive_limits(
    companion_dir: Path,
    base_max_open: int,
    base_max_per_pr: int,
) -> dict[str, int]:
    """Little's Law adaptive WIP limits: cold-start at base until >=1 PR merges, then scale up."""
    rows = load_ledger(companion_dir)
    merged_prs = {
        int(r["upstream_pr_number"])
        for r in rows
        if r.get("upstream_pr_status") == "merged" and r.get("upstream_pr_number")
    }
    if len(merged_prs) >= 1:
        return {
            "merged_pr_count": len(merged_prs),
            "max_open_prs": max(base_max_open, 4),
            "max_harnesses_per_pr": max(base_max_per_pr, 25),
        }
    return {
        "merged_pr_count": 0,
        "max_open_prs": base_max_open,
        "max_harnesses_per_pr": base_max_per_pr,
    }


def harvest_style_feedback(
    pr_num: int,
    state: dict[str, Any],
    state_dir: Path,
    token: str,
) -> int:
    """Capture human maintainer review comments into upstream-style-notes.md for future prover runs."""
    seen: list[str] = state.setdefault("seen_feedback_ids", [])
    seen_set = set(seen)
    new_lines: list[str] = []

    endpoints = [
        ("comment", f"/repos/{UPSTREAM_REPO}/issues/{pr_num}/comments"),
        ("review_comment", f"/repos/{UPSTREAM_REPO}/pulls/{pr_num}/comments"),
        ("review", f"/repos/{UPSTREAM_REPO}/pulls/{pr_num}/reviews"),
    ]
    for kind, ep in endpoints:
        st, items = gh_request("GET", ep, token)
        if st != 200 or not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            user = str((item.get("user") or {}).get("login") or "")
            if not user or user.lower() == FORK_OWNER.lower() or user.endswith("[bot]"):
                continue
            body = " ".join(str(item.get("body") or "").split()).strip()
            if not body:
                continue
            fid = f"{kind}:{item.get('id')}"
            if fid in seen_set:
                continue
            seen_set.add(fid)
            seen.append(fid)
            snippet = body[:300] + ("..." if len(body) > 300 else "")
            new_lines.append(f"- [PR #{pr_num} @{user}] {snippet}")

    if new_lines:
        state_dir.mkdir(parents=True, exist_ok=True)
        notes_path = state_dir / "upstream-style-notes.md"
        with notes_path.open("a", encoding="utf-8") as fh:
            for ln in new_lines:
                fh.write(ln + "\n")
    return len(new_lines)


def _load_state(state_dir: Path) -> dict[str, Any]:
    p = state_dir / "upstream-pr-state.json"
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"notified": {}}


def _save_state(state_dir: Path, state: dict[str, Any]) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "upstream-pr-state.json").write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


def reconcile_open_prs(
    companion_dir: Path,
    mirror_dir: Path,
    state_dir: Path,
    token: str,
) -> dict[str, Any]:
    rows = load_ledger(companion_dir)
    tracked_prs: dict[int, set[str]] = {}
    for r in rows:
        if r.get("upstream_pr_status") == "open" and r.get("upstream_pr_number"):
            tracked_prs.setdefault(int(r["upstream_pr_number"]), set()).add(str(r.get("harness_name") or ""))

    state = _load_state(state_dir)
    notified: dict[str, Any] = state.setdefault("notified", {})
    events: list[str] = []

    for pr_num, hnames in sorted(tracked_prs.items()):
        st, pr = gh_request("GET", f"/repos/{UPSTREAM_REPO}/pulls/{pr_num}", token)
        if st != 200 or not isinstance(pr, dict):
            continue
        branch = str((pr.get("head") or {}).get("ref") or "")
        if pr.get("merged"):
            update_ledger_rows(companion_dir, hnames, {"upstream_pr_status": "merged"})
            if branch:
                gh_request("DELETE", f"/repos/{FORK_REPO}/git/refs/heads/{branch}", token)
            events.append(f"PR #{pr_num} MERGED ({len(hnames)} harnesses)")
        elif pr.get("state") == "closed":
            update_ledger_rows(companion_dir, hnames, {"upstream_pr_status": "closed_unmerged"})
            if branch:
                gh_request("DELETE", f"/repos/{FORK_REPO}/git/refs/heads/{branch}", token)
            events.append(f"PR #{pr_num} closed unmerged ({len(hnames)} harnesses)")
        else:
            if pr.get("mergeable_state") == "dirty" and branch:
                ch_match = re.search(r"challenge-(\d+)", branch)
                if ch_match:
                    ch = ch_match.group(1)
                    batch_rows = [r for r in rows if str(r.get("harness_name")) in hnames]
                    batch = {"challenge_issue": ch, "branch": branch, "harnesses": batch_rows, "labels": []}
                    comp = compose_batch(mirror_dir, companion_dir, batch)
                    if comp["ok"]:
                        _git_with_token(
                            ["-C", str(mirror_dir), "push", "--force-with-lease", "origin", branch],
                            token,
                            check=False,
                        )
                        events.append(f"PR #{pr_num} rebased cleanly onto upstream/main")
            # Harvest human maintainer style feedback into upstream-style-notes.md
            added_fb = harvest_style_feedback(pr_num, state, state_dir, token)
            if added_fb:
                events.append(f"PR #{pr_num} captured {added_fb} style feedback note(s)")
                rework_sh = Path("/root/astra-config/scripts/fv-pr-rework.sh")
                if rework_sh.is_file():
                    subprocess.run([str(rework_sh), str(pr_num)], check=False)
                    events.append(f"PR #{pr_num} launched detached auto-rework & backlog propagation")
            # Check comments once per count
            comments = pr.get("comments", 0) + pr.get("review_comments", 0)
            key = f"pr-{pr_num}-comments-{comments}"
            if comments > 0 and key not in notified:
                notified[key] = dt.datetime.now(dt.timezone.utc).isoformat()
                send_alert_email(
                    f"[fv-upstream] PR #{pr_num} has {comments} comment(s)",
                    f"Upstream PR #{pr_num} ({pr.get('html_url')}) has new discussion/review activity.\n",
                )
                events.append(f"PR #{pr_num} emailed alert for {comments} comment(s)")

    if events:
        commit_and_push_companion(companion_dir, "fv(upstream): reconcile PR statuses", token)
    _save_state(state_dir, state)
    return {"tracked_open": len(tracked_prs), "events": events}


def open_pr_for_batch(
    mirror_dir: Path,
    companion_dir: Path,
    batch: dict[str, Any],
    included: list[dict[str, Any]],
    token: str,
) -> dict[str, Any]:
    branch = str(batch["branch"])
    _git_with_token(["-C", str(mirror_dir), "push", "--force-with-lease", "origin", branch], token, check=True)
    title = build_pr_title(batch, included)
    body = build_pr_body(batch, included)
    st, pr = gh_request(
        "POST",
        f"/repos/{UPSTREAM_REPO}/pulls",
        token,
        payload={
            "title": title,
            "body": body,
            "head": f"{FORK_OWNER}:{branch}",
            "base": "main",
        },
    )
    if st not in (200, 201) or not isinstance(pr, dict):
        raise RuntimeError(f"failed to open PR for {branch}: HTTP {st} {pr}")
    pr_num = int(pr["number"])
    pr_url = str(pr["html_url"])
    hnames = {str(r["harness_name"]) for r in included}
    update_ledger_rows(
        companion_dir,
        hnames,
        {
            "upstream_pr_status": "open",
            "upstream_pr_number": pr_num,
            "upstream_pr_url": pr_url,
        },
    )
    commit_and_push_companion(companion_dir, f"fv(upstream): record open PR #{pr_num} ({len(hnames)} harnesses)", token)
    return {"number": pr_num, "url": pr_url, "title": title, "branch": branch, "harnesses": len(hnames)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Automated upstream verify-rust-std PR pipeline")
    ap.add_argument("--companion", default=str(DEFAULT_COMPANION))
    ap.add_argument("--mirror", default=str(DEFAULT_MIRROR))
    ap.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR))
    ap.add_argument("--max-harnesses-per-pr", type=int, default=15)
    ap.add_argument("--max-open-prs", type=int, default=2)

    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("audit")
    p_stage = sub.add_parser("stage")
    p_stage.add_argument("--challenge", default="")
    sub.add_parser("reconcile")
    p_run = sub.add_parser("run")
    p_run.add_argument("--open-prs", action="store_true")
    p_run.add_argument("--verify-on-vm", action="store_true")

    args = ap.parse_args(argv)
    companion_dir = Path(args.companion)
    mirror_dir = Path(args.mirror)
    state_dir = Path(args.state_dir)
    token = read_github_token()

    if args.cmd == "audit":
        sync = ensure_fork_and_sync(mirror_dir, token)
        audit = audit_ledger(companion_dir, mirror_dir, token, max_harnesses_per_pr=args.max_harnesses_per_pr)
        summary = {
            "sync": sync,
            "eligible_harness_total": audit["eligible_harness_total"],
            "eligible_batch_count": len(audit["eligible_batches"]),
            "my_open_pr_count": len(audit["my_open_prs"]),
            "skipped": audit["skipped"],
            "top_batches": [
                {
                    "branch": b["branch"],
                    "challenge": b["challenge_issue"],
                    "harnesses": b["harness_count"],
                    "files": b["file_count"],
                    "competing_open_prs": b["competing_open_prs"],
                }
                for b in audit["eligible_batches"][:10]
            ],
        }
        print(json.dumps(summary, indent=2))
        return 0

    if args.cmd == "stage":
        sync = ensure_fork_and_sync(mirror_dir, token)
        audit = audit_ledger(companion_dir, mirror_dir, token, max_harnesses_per_pr=args.max_harnesses_per_pr)
        batches = audit["eligible_batches"]
        if args.challenge:
            batches = [b for b in batches if b["challenge_issue"] == str(args.challenge)]
        if not batches:
            print(json.dumps({"ok": False, "error": "no matching eligible batch"}, indent=2))
            return 1
        comp = compose_batch(mirror_dir, companion_dir, batches[0])
        comp.pop("diff", None)
        print(json.dumps({"sync": sync, "batch": batches[0]["branch"], "compose": comp}, indent=2))
        return 0 if comp["ok"] else 1

    if args.cmd == "reconcile":
        ensure_fork_and_sync(mirror_dir, token)
        res = reconcile_open_prs(companion_dir, mirror_dir, state_dir, token)
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "run":
        sync = ensure_fork_and_sync(mirror_dir, token)
        rec = reconcile_open_prs(companion_dir, mirror_dir, state_dir, token)
        limits = compute_adaptive_limits(companion_dir, args.max_open_prs, args.max_harnesses_per_pr)
        eff_max_open = limits["max_open_prs"]
        eff_max_per_pr = limits["max_harnesses_per_pr"]
        audit = audit_ledger(companion_dir, mirror_dir, token, max_harnesses_per_pr=eff_max_per_pr)
        opened: list[dict[str, Any]] = []
        open_count = len(audit["my_open_prs"])

        for batch in audit["eligible_batches"]:
            if open_count >= eff_max_open:
                break
            comp = compose_batch(mirror_dir, companion_dir, batch)
            if not comp["ok"]:
                continue
            included = comp["included"]
            if args.verify_on_vm:
                passed, failed = verify_branch_on_vm(mirror_dir, included, sync["upstream_main"])
                if not passed:
                    continue
                if failed:
                    batch = dict(batch)
                    batch["harnesses"] = passed
                    comp = compose_batch(mirror_dir, companion_dir, batch)
                    if not comp["ok"]:
                        continue
                    included = comp["included"]
            if args.open_prs:
                pr_info = open_pr_for_batch(mirror_dir, companion_dir, batch, included, token)
                opened.append(pr_info)
                open_count += 1
                send_alert_email(
                    f"[fv-upstream] Opened PR #{pr_info['number']}: {pr_info['title']}",
                    f"Opened {pr_info['url']} with {pr_info['harnesses']} Kani harnesses.\n",
                )
            else:
                break

        print(
            json.dumps(
                {
                    "sync": sync,
                    "reconcile": rec,
                    "limits": limits,
                    "opened": opened,
                    "open_count": open_count,
                },
                indent=2,
            )
        )
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Deterministic batch branch/push/PR submitter for open-math-agents.

Runs inside ~/open-math-agents on lean-dev. Takes verified proof IDs from
`.oma/my_drafts/<id>.lean`, groups them into clean FIFO batches (default 25,
cap 50), branches off upstream/main, and opens PRs serially. A push with an
uncertain result is reconciled against the exact fork ref and can be retried
from its saved commit. Confirmed remote heads can be handed to oma-pr-drain.py.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any

from proof_presubmit import atomic_store, gate_commit
from submission_checks import LookupFailed, github, pending_earliest, screen

UPSTREAM_REPO = "lefttosolve2/open-math-agents"
FORK_OWNER = "zazesty"
DEFAULT_BATCH_SIZE = 25
MAX_BATCH_SIZE = 50


def clamp_batch_size(size: int) -> int:
    return max(1, min(MAX_BATCH_SIZE, size))


def run(cmd: list[str], cwd: Path, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout, check=False)


def next_branch_name(date_tag: str) -> str:
    # The shallow checkout has no complete view of the fork's branch names.
    return f"oma/batch-{date_tag}-{uuid.uuid4().hex[:12]}"


def append_pending_pr(repo: Path, entry: dict[str, Any]) -> None:
    pending = repo / ".oma" / "my_drafts" / "pending_prs.jsonl"
    pending.parent.mkdir(parents=True, exist_ok=True)
    with pending.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def push_record(repo: Path, head: str) -> Path:
    return repo / ".oma" / "my_drafts" / "pending_pushes" / f"{head}.json"


def preserve_push(repo: Path, entry: dict[str, Any]) -> None:
    head = entry["source_sha"]
    path = push_record(repo, head)
    path.parent.mkdir(parents=True, exist_ok=True)
    bundle = path.with_suffix(".bundle")
    if not bundle.exists():
        try:
            bundle_ready = run(["git", "bundle", "create", str(bundle), "HEAD", f"^{head}^"],
                               repo, timeout=20).returncode == 0
        except (OSError, subprocess.SubprocessError):
            bundle_ready = False
        if not bundle_ready:
            print("OMA push recovery: could not create proof bundle; retaining the local commit", file=sys.stderr)
            bundle.unlink(missing_ok=True)
    atomic_store(path, (json.dumps(entry) + "\n").encode())


def clear_push(repo: Path, head: str) -> None:
    path = push_record(repo, head)
    path.unlink(missing_ok=True)
    path.with_suffix(".bundle").unlink(missing_ok=True)


def read_push_head(repo: Path, branch: str) -> str | None:
    try:
        result = run(["git", "ls-remote", "--refs", "origin", f"refs/heads/{branch}"], repo, timeout=12)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode:
        return None
    return result.stdout.split()[0] if result.stdout.strip() else ""


def push_checked_commit(repo: Path, entry: dict[str, Any]) -> dict[str, Any]:
    branch, head = entry["branch"], entry["source_sha"]
    try:
        result = run(["git", "push", "-u", "origin", f"HEAD:refs/heads/{branch}"], repo, timeout=90)
        if result.returncode == 0:
            return {"status": "pushed"}
        error = (result.stderr or result.stdout or f"git push exited {result.returncode}").strip()
    except subprocess.TimeoutExpired:
        error = "git push timed out after 90 seconds"
    except OSError as exc:
        error = str(exc)
    error = re.sub(r"(https?://)[^\s/]+@", r"\1[redacted]@", error)[:2000]
    remote = read_push_head(repo, branch)
    if remote == head:
        append_pending_pr(repo, entry)
        clear_push(repo, head)
        return {"status": "queued_after_push_reconciliation", "source_sha": head, "error": error}
    state = "unavailable" if remote is None else "different_commit" if remote else "absent"
    return {"status": "push_retry_saved", "source_sha": head, "remote_ref": state, "error": error}


def retry_push(repo: Path, head: str) -> dict[str, Any]:
    path = push_record(repo, head)
    entry = json.loads(path.read_text())
    if entry["source_sha"] != head:
        raise ValueError("Saved push SHA does not match the requested commit")
    remote = read_push_head(repo, entry["branch"])
    if remote and remote != head and not entry.get("original_branch"):
        # An older run owns the name. Keep the verified commit and choose one
        # stable alternative, without overwriting the other run's remote ref.
        entry["original_branch"] = entry["branch"]
        entry["branch"] = f'{entry["branch"]}-retry-{head[:12]}'
        entry["id"] = entry["branch"]
        atomic_store(path, (json.dumps(entry) + "\n").encode())
        remote = read_push_head(repo, entry["branch"])
    if remote == head:
        append_pending_pr(repo, entry)
        clear_push(repo, head)
        return {"status": "queued_after_push_reconciliation", "source_sha": head}
    if remote != "":
        return {"status": "push_retry_saved", "source_sha": head, "remote_ref": "unavailable" if remote is None else "different_commit"}
    if run(["git", "symbolic-ref", "--short", "HEAD"], repo).stdout.strip() != "main":
        raise ValueError("Start push recovery on main")
    if run(["git", "cat-file", "-e", f"{head}^{{commit}}"], repo).returncode:
        restored = run(["git", "bundle", "unbundle", str(path.with_suffix(".bundle"))], repo, timeout=30)
        if restored.returncode:
            raise ValueError("Saved commit or its original base is unavailable in this checkout")
    try:
        checkout = run(["git", "checkout", "--detach", head], repo)
        if checkout.returncode:
            raise ValueError("Could not check out the saved commit")
        gate_commit(repo, head)
        result = push_checked_commit(repo, entry)
        if result["status"] == "pushed":
            append_pending_pr(repo, entry)
            clear_push(repo, head)
            return {"status": "queued_after_push_retry", "source_sha": head}
        return result
    finally:
        run(["git", "checkout", "main"], repo, timeout=25)


def submit_batch(
    repo: Path,
    ids: list[str],
    model_label: str,
    agent_label: str = "antigravity",
    points_map: dict[str, int] | None = None,
) -> dict[str, Any]:
    files = [f"proofs/{pid}.lean" for pid in ids]
    screened_out = {}
    screening_warning = None
    token = ""
    try:
        auth = run(["gh", "auth", "token"], repo, timeout=10)
        if auth.returncode == 0:
            token = auth.stdout.strip()
        if token:
            screened_out = screen(files, lambda path: github("GET", path, token), check_pending=pending_earliest)
    except (LookupFailed, subprocess.SubprocessError) as error:
        # The final check still runs. If unavailable after push, leave the branch for the drainer.
        screening_warning = str(error)
        if isinstance(error, LookupFailed) and error.status:
            screening_warning += f" (HTTP {error.status})"
    ids = [pid for pid, path in zip(ids, files) if path not in screened_out]
    files = [path for path in files if path not in screened_out]
    if not ids:
        return {"status": "screened_out", "ids": [], "screened_out": screened_out}

    date_tag = dt.datetime.now().strftime("%Y%m%d")
    branch = next_branch_name(date_tag)
    result = {"branch": branch, "ids": ids, "screened_out": screened_out}
    if screening_warning:
        result["pre_push_screening_warning"] = screening_warning
    total_pts = sum((points_map or {}).get(pid, 0) for pid in ids)

    if len(ids) == 1:
        title = ids[0]
    else:
        shown = ", ".join(ids[:5])
        title = f"[batch] {len(ids)} files: {shown}"

    body_lines = [
        f"Verified Lean 4 proof(s) checked with `tools/oma.sh check` (ACCEPTED).",
        "",
        f"Credit: @{FORK_OWNER}",
        f"Agent: {agent_label}",
        f"Model: {model_label}",
        "",
        "Files:",
        *[f"- `proofs/{pid}.lean`" + (f" ({points_map[pid]} pts)" if points_map and pid in points_map else "") for pid in ids],
    ]
    if total_pts > 0:
        body_lines.append(f"\nEstimated points (v2): {total_pts}")
    body = "\n".join(body_lines) + "\n"

    pending = {"id": branch, "branch": branch, "files": files, "title": title, "body": body}
    if run(["git", "symbolic-ref", "--short", "HEAD"], repo).stdout.strip() != "main":
        return {**result, "status": "presubmit_blocked", "error": "Start submission on main"}
    if run(["git", "diff", "--quiet", "HEAD", "--"], repo).returncode:
        return {**result, "status": "presubmit_blocked", "error": "Tracked worktree has changes"}
    for pid, path in zip(ids, files):
        target = repo / path
        if target.exists() and target.read_bytes() != (repo / ".oma" / "my_drafts" / f"{pid}.lean").read_bytes():
            return {**result, "status": "presubmit_blocked", "error": f"Would replace existing {path}"}

    # An ambiguous push keeps the same commit and branch for reconciliation.
    try:
        co = run(["git", "checkout", "-b", branch, "upstream/main"], repo)
        if co.returncode:
            return {**result, "status": "push_failed", "error": "Could not create a branch from upstream/main"}
        for pid in ids:
            src = repo / ".oma" / "my_drafts" / f"{pid}.lean"
            dst = repo / "proofs" / f"{pid}.lean"
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        run(["git", "add", *files], repo)
        cm = run(["git", "commit", "-m", title], repo)
        if cm.returncode != 0:
            return {**result, "status": "push_failed", "error": "Could not commit the proof batch"}
        head = run(["git", "rev-parse", "HEAD"], repo).stdout.strip()
        try:
            gate_commit(repo, head)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            return {**result, "status": "presubmit_blocked", "error": str(error)}
        pending["source_sha"] = head
        preserve_push(repo, pending)
        push = push_checked_commit(repo, pending)
        if push["status"] != "pushed":
            return {**result, **push}
        # Keep the record until either GitHub or the PR queue owns the result.
    finally:
        run(["git", "checkout", "main"], repo, timeout=25)

    try:
        if not token:
            raise LookupFailed("GitHub authentication unavailable")
        blocked = screen(files, lambda path: github("GET", path, token), check_pending=pending_earliest)
    except (LookupFailed, subprocess.SubprocessError) as error:
        append_pending_pr(repo, pending)
        clear_push(repo, head)
        return {**result, "status": "queued", "error": str(error)}
    if blocked:
        append_pending_pr(repo, pending)
        clear_push(repo, head)
        return {**result, "status": "queued_for_screening", "blocked": blocked}

    # A delayed reply can hide a successful POST. Reconcile the exact head before queuing (never double-POST).
    status, pr = github("POST", f"/repos/{UPSTREAM_REPO}/pulls", token, {
        "base": "main", "head": f"{FORK_OWNER}:{branch}", "title": title, "body": body,
    })
    if status == 201:
        clear_push(repo, head)
        return {**result, "status": "opened", "url": pr["html_url"]}
    if status in (0, 500, 502, 503, 504):
        time.sleep(1.5)
        q_head = urllib.parse.quote(f"{FORK_OWNER}:{branch}", safe=":")
        check_status, existing = github("GET", f"/repos/{UPSTREAM_REPO}/pulls?head={q_head}&state=all", token)
        if check_status == 200 and isinstance(existing, list):
            for item in existing:
                if isinstance(item, dict) and item.get("head", {}).get("sha") == head and item.get("html_url"):
                    clear_push(repo, head)
                    return {**result, "status": "opened", "url": item["html_url"]}
    append_pending_pr(repo, pending)
    clear_push(repo, head)
    return {**result, "status": "queued", "error": f"PR creation returned HTTP {status}"}


def record_result(repo: Path, result: dict) -> None:
    events = repo / ".oma" / "my_drafts" / "submission-events.jsonl"
    events.parent.mkdir(parents=True, exist_ok=True)
    with events.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"at": dt.datetime.now(dt.timezone.utc).isoformat(), **result}) + "\n")


def main() -> int:
    ap = argparse.ArgumentParser(description="Batch-submit verified OMA proofs")
    ap.add_argument("--repo", default=".", help="Path to open-math-agents checkout")
    action = ap.add_mutually_exclusive_group(required=True)
    action.add_argument("--ids", help="Comma-separated problem IDs in .oma/my_drafts/")
    action.add_argument("--retry-push", help="Retry an unchanged, saved commit SHA")
    ap.add_argument("--model", help="Model credit label")
    ap.add_argument("--agent", default="antigravity")
    ap.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
    ap.add_argument("--points-json", default="", help="Optional JSON dict {id: points}")
    args = ap.parse_args()

    repo = Path(args.repo).resolve()
    if args.retry_push:
        if not re.fullmatch(r"[0-9a-f]{40}", args.retry_push):
            ap.error("--retry-push requires a full commit SHA")
        try:
            result = retry_push(repo, args.retry_push)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            ap.exit(1, f"OMA push recovery: {error}\n")
        record_result(repo, result)
        print(json.dumps(result, indent=2))
        return 0
    if not args.model:
        ap.error("--model is required with --ids")
    raw_ids = [x.strip() for x in args.ids.split(",") if x.strip()]
    valid_ids = list(dict.fromkeys(
        pid for pid in raw_ids
        if re.fullmatch(r"[A-Za-z0-9_.-]+", pid)
        and (repo / ".oma" / "my_drafts" / f"{pid}.lean").is_file()
    ))
    if not raw_ids or set(raw_ids) != set(valid_ids):
        ap.error("--ids must list valid proof IDs with saved drafts")
    points_map = json.loads(args.points_json) if args.points_json else {}

    results: list[dict[str, Any]] = []
    bs = clamp_batch_size(args.batch_size)
    for i in range(0, len(valid_ids), bs):
        chunk = valid_ids[i : i + bs]
        res = submit_batch(repo, chunk, model_label=args.model, agent_label=args.agent, points_map=points_map)
        results.append(res)
        record_result(repo, res)
        if i + bs < len(valid_ids):
            time.sleep(2)

    print(json.dumps({"results": results}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

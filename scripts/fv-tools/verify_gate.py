#!/usr/bin/env python3
"""verify_gate.py — Anti-cheat patch integrity, Kani execution, negative control, and ledger/scoreboard."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

BANNED_PATTERNS = (
    ("kani::assume(false)", re.compile(r"\bkani::assume\s*\(\s*false\s*\)")),
    ("assume!(false)", re.compile(r"\bassume!\s*\(\s*false\s*\)")),
    ("#[kani::stub", re.compile(r"#\s*\[\s*kani::stub\b")),
    ("todo!(", re.compile(r"\btodo!\s*\(")),
    ("unimplemented!(", re.compile(r"\bunimplemented!\s*\(")),
    ("std::process::exit", re.compile(r"\bstd::process::exit\b")),
)

ASSERTION_OR_UNSAFE_RE = re.compile(
    r"\bunsafe\b|\bassert!\s*\(|\bassert_eq!\s*\(|\bassert_ne!\s*\(|\bkani::assert\s*\(|#\s*\[\s*kani::(?:ensures|requires)\b"
)
PROOF_ATTR_RE = re.compile(r"#\s*\[\s*kani::proof\s*\]")
FN_DECL_RE = re.compile(r"\b(?:pub(?:\([^)]*\))?\s+)?(?:unsafe\s+)?fn\s+([A-Za-z0-9_]+)\s*\(")
RSS_RE = re.compile(r"Maximum resident set size \(kbytes\):\s*(\d+)")

SCOREBOARD_START = "<!-- SCOREBOARD:START -->"
SCOREBOARD_END = "<!-- SCOREBOARD:END -->"
NEG_CONTROL_STMT = '    kani::assert(false, "fv-negative-control");'


def check_patch_integrity(diff_text: str) -> dict[str, Any]:
    """Validate a unified git diff for Kani proof harnesses in library/."""
    errors: list[str] = []
    files: list[str] = []
    added_lines: list[str] = []
    removed_lines: list[str] = []

    if not diff_text or not diff_text.strip():
        return {
            "ok": False,
            "errors": ["empty diff"],
            "files": [],
            "harnesses": [],
            "touches_unsafe": False,
        }

    in_hunk = False
    for raw in diff_text.splitlines():
        if raw.startswith("+++ "):
            target = raw[4:].strip()
            if target == "/dev/null":
                errors.append("file deletion is not allowed")
                continue
            rel = target[2:] if target.startswith("b/") else target
            files.append(rel)
            if not rel.startswith("library/"):
                errors.append(f"file outside library/: {rel}")
            in_hunk = False
            continue
        if raw.startswith("--- ") or raw.startswith("diff --git") or raw.startswith("index "):
            in_hunk = False
            continue
        if raw.startswith("@@ "):
            in_hunk = True
            continue
        if not in_hunk:
            continue
        if raw.startswith("+"):
            added_lines.append(raw[1:])
        elif raw.startswith("-"):
            body = raw[1:].strip()
            if body and not body.startswith("//"):
                removed_lines.append(body)

    if not files:
        errors.append("no modified files found in diff")

    if removed_lines:
        errors.append(
            f"removed {len(removed_lines)} non-comment line(s); production code edits/deletions are disallowed"
        )

    for label, pat in BANNED_PATTERNS:
        for line in added_lines:
            stripped = line.strip()
            if stripped.startswith("//"):
                continue
            if pat.search(line):
                errors.append(f"banned anti-cheat pattern found: {label}")
                break

    harnesses: list[str] = []
    for i, line in enumerate(added_lines):
        if PROOF_ATTR_RE.search(line):
            window = added_lines[i + 1 : i + 6]
            for wline in window:
                m = FN_DECL_RE.search(wline)
                if m:
                    name = m.group(1)
                    if name not in harnesses:
                        harnesses.append(name)
                    break

    if not harnesses:
        errors.append("no added #[kani::proof] harness function found")

    touches_unsafe = any(
        re.search(r"\bunsafe\b", ln) for ln in added_lines if not ln.strip().startswith("//")
    )
    has_real_check = any(
        ASSERTION_OR_UNSAFE_RE.search(ln) for ln in added_lines if not ln.strip().startswith("//")
    )
    if not has_real_check:
        errors.append("added lines contain no unsafe call or assertion/contract")

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "files": files,
        "harnesses": harnesses,
        "touches_unsafe": touches_unsafe,
    }


def inject_negative_control(source_text: str, harness_name: str) -> str:
    """Inject kani::assert(false, \"fv-negative-control\"); right before harness closing brace."""
    fn_pat = re.compile(
        r"\b(?:pub(?:\([^)]*\))?\s+)?(?:unsafe\s+)?fn\s+" + re.escape(harness_name) + r"\s*\("
    )
    lines = source_text.splitlines(keepends=True)
    proof_seen_at: int | None = None
    fn_line_idx: int | None = None

    for idx, line in enumerate(lines):
        if PROOF_ATTR_RE.search(line):
            proof_seen_at = idx
            continue
        if proof_seen_at is not None and (idx - proof_seen_at) <= 6:
            if fn_pat.search(line):
                fn_line_idx = idx
                break
        elif proof_seen_at is not None and (idx - proof_seen_at) > 6:
            proof_seen_at = None

    if fn_line_idx is None:
        raise ValueError(f"harness #[kani::proof] fn {harness_name} not found")

    start_pos = sum(len(l) for l in lines[:fn_line_idx])
    n = len(source_text)
    i = start_pos
    brace_depth = 0
    found_open = False
    in_line_comment = False
    in_block_comment = False
    in_string = False
    escape = False

    while i < n:
        ch = source_text[i]
        nxt = source_text[i + 1] if i + 1 < n else ""

        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue

        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue

        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            i += 1
            continue

        if ch == "/" and nxt == "/":
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if ch == '"':
            in_string = True
            i += 1
            continue

        if ch == "{":
            brace_depth += 1
            found_open = True
        elif ch == "}":
            if found_open:
                brace_depth -= 1
                if brace_depth == 0:
                    prefix = source_text[:i]
                    if prefix and not prefix.endswith("\n"):
                        injection = "\n" + NEG_CONTROL_STMT + "\n"
                    else:
                        injection = NEG_CONTROL_STMT + "\n"
                    return prefix + injection + source_text[i:]
        i += 1

    raise ValueError(f"unbalanced braces while scanning harness {harness_name}")


def _parse_peak_rss_mb(output: str) -> float:
    m = RSS_RE.search(output)
    if not m:
        return 0.0
    return round(int(m.group(1)) / 1024.0, 1)


def _derive_kani_fqn(source_relpath: str, source_text: str, bare_name: str) -> str:
    """Derive the Kani fully-qualified harness name from source path and nested mod blocks."""
    rel = source_relpath.replace("\\", "/")
    file_mods: list[str] = []
    if "/src/" in rel:
        after_src = rel.split("/src/", 1)[1]
        if after_src.endswith("/mod.rs"):
            after_src = after_src[: -len("/mod.rs")]
        elif after_src.endswith("/lib.rs") or after_src == "lib.rs":
            after_src = ""
        elif after_src.endswith(".rs"):
            after_src = after_src[:-3]
        file_mods = [part for part in after_src.split("/") if part]

    fn_pat = re.compile(
        r"\b(?:pub(?:\([^)]*\))?\s+)?(?:unsafe\s+)?fn\s+" + re.escape(bare_name) + r"\s*\("
    )
    lines = source_text.splitlines(keepends=True)
    proof_seen_at: int | None = None
    fn_line_idx: int | None = None
    for idx, line in enumerate(lines):
        if PROOF_ATTR_RE.search(line):
            proof_seen_at = idx
            continue
        if proof_seen_at is not None and (idx - proof_seen_at) <= 6:
            if fn_pat.search(line):
                fn_line_idx = idx
                break
        elif proof_seen_at is not None and (idx - proof_seen_at) > 6:
            proof_seen_at = None

    if fn_line_idx is None:
        return "::".join(file_mods + [bare_name])

    target_pos = sum(len(l) for l in lines[:fn_line_idx])
    mod_decl_re = re.compile(r"\bmod\s+([A-Za-z_][A-Za-z0-9_]*)\s*$")
    mod_stack: list[tuple[int, str]] = []
    brace_depth = 0
    in_line_comment = False
    in_block_comment = False
    in_string = False
    escape = False
    i = 0
    n = min(target_pos, len(source_text))
    while i < n:
        ch = source_text[i]
        nxt = source_text[i + 1] if i + 1 < n else ""
        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue
        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == "/" and nxt == "/":
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if ch == '"':
            in_string = True
            i += 1
            continue
        if ch == "{":
            brace_depth += 1
            lookback = source_text[max(0, i - 80) : i]
            # Strip trailing line comments/whitespace in lookback safely
            lookback = re.sub(r"//[^\n]*", "", lookback).rstrip()
            m = mod_decl_re.search(lookback)
            if m:
                mod_stack.append((brace_depth, m.group(1)))
        elif ch == "}":
            while mod_stack and mod_stack[-1][0] >= brace_depth:
                mod_stack.pop()
            if brace_depth > 0:
                brace_depth -= 1
        i += 1

    inner_mods = [name for _, name in mod_stack]
    return "::".join(file_mods + inner_mods + [bare_name])


def _run_kani_once(
    repo_dir: Path,
    harness_name: str,
    timeout_sec: int,
    exact: bool = True,
) -> dict[str, Any]:
    kani_args = ["--harness", harness_name]
    if exact:
        kani_args.append("--exact")
    kani_args.extend(["--jobs=1", "--output-format=terse"])
    cmd = [
        "/usr/bin/time",
        "-v",
        "bash",
        str(repo_dir / "scripts" / "run-kani.sh"),
        "--path",
        str(repo_dir),
        "--kani-args",
        *kani_args,
    ]
    env = os.environ.copy()
    env["KANI_JOBS"] = "1"
    cargo_bin = str(Path.home() / ".cargo" / "bin")
    cur_path = env.get("PATH", "")
    if cargo_bin not in cur_path.split(os.pathsep):
        env["PATH"] = f"{cargo_bin}{os.pathsep}{cur_path}" if cur_path else cargo_bin
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            cwd=repo_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
        elapsed = round(time.monotonic() - t0, 2)
        combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
        return {
            "rc": proc.returncode,
            "seconds": elapsed,
            "peak_rss_mb": _parse_peak_rss_mb(combined),
            "output": combined,
            "timed_out": False,
        }
    except subprocess.TimeoutExpired as exc:
        elapsed = round(time.monotonic() - t0, 2)
        combined = str(exc.stdout or "") + "\n" + str(exc.stderr or "")
        return {
            "rc": -1,
            "seconds": elapsed,
            "peak_rss_mb": _parse_peak_rss_mb(combined),
            "output": combined,
            "timed_out": True,
        }


def verify_harness_with_kani(
    repo_dir: Path,
    source_relpath: str,
    harness_name: str,
    kani_timeout_sec: int = 900,
    kani_harness: str = "",
) -> dict[str, Any]:
    """Run patch integrity check, real Kani verification, and negative control."""
    bare_name = harness_name.split("::")[-1]
    diff_proc = subprocess.run(
        ["git", "-C", str(repo_dir), "diff", "--", "library/"],
        capture_output=True,
        text=True,
        check=False,
    )
    diff_text = diff_proc.stdout
    integrity = check_patch_integrity(diff_text)

    upstream_commit = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()

    kani_commit = ""
    toml_path = repo_dir / "tool_config" / "kani-version.toml"
    if toml_path.exists():
        m = re.search(r'^commit\s*=\s*"([^"]+)"', toml_path.read_text(), re.M)
        if m:
            kani_commit = m.group(1)

    if not integrity["ok"]:
        return {
            "verified": False,
            "harness_name": bare_name,
            "kani_harness": kani_harness or harness_name,
            "source_relpath": source_relpath,
            "integrity": integrity,
            "kani_seconds": 0.0,
            "peak_rss_mb": 0.0,
            "neg_control_passed": False,
            "neg_control_seconds": 0.0,
            "upstream_commit": upstream_commit,
            "kani_commit": kani_commit,
            "error": "patch integrity failed: " + "; ".join(integrity["errors"]),
        }

    if bare_name not in integrity["harnesses"]:
        return {
            "verified": False,
            "harness_name": bare_name,
            "kani_harness": kani_harness or harness_name,
            "source_relpath": source_relpath,
            "integrity": integrity,
            "kani_seconds": 0.0,
            "peak_rss_mb": 0.0,
            "neg_control_passed": False,
            "neg_control_seconds": 0.0,
            "upstream_commit": upstream_commit,
            "kani_commit": kani_commit,
            "error": f"harness {bare_name} not found in added #[kani::proof] list",
        }

    src_path = repo_dir / source_relpath
    original_text = src_path.read_text(encoding="utf-8")

    if kani_harness:
        resolved_kani_harness, use_exact = kani_harness, True
    elif "::" in harness_name:
        resolved_kani_harness, use_exact = harness_name, True
    else:
        resolved_kani_harness = _derive_kani_fqn(source_relpath, original_text, bare_name)
        use_exact = True

    pos = _run_kani_once(repo_dir, resolved_kani_harness, kani_timeout_sec, exact=use_exact)
    if (
        use_exact
        and pos["rc"] != 0
        and (
            "Please specify the fully-qualified name of a harness" in pos["output"]
            or "Failed to match the following harness(es)" in pos["output"]
        )
    ):
        retry = _run_kani_once(repo_dir, bare_name, kani_timeout_sec, exact=False)
        if retry["rc"] == 0 and "VERIFICATION:- SUCCESSFUL" in retry["output"]:
            if (
                "Complete - 1 successfully verified harnesses" in retry["output"]
                or "Complete - " not in retry["output"]
            ):
                pos = retry
                resolved_kani_harness = bare_name
                use_exact = False

    pos_ok = (pos["rc"] == 0) and ("VERIFICATION:- SUCCESSFUL" in pos["output"])
    if not pos_ok:
        return {
            "verified": False,
            "harness_name": bare_name,
            "kani_harness": resolved_kani_harness,
            "source_relpath": source_relpath,
            "integrity": integrity,
            "kani_seconds": pos["seconds"],
            "peak_rss_mb": pos["peak_rss_mb"],
            "neg_control_passed": False,
            "neg_control_seconds": 0.0,
            "upstream_commit": upstream_commit,
            "kani_commit": kani_commit,
            "error": "Kani verification failed or timed out",
            "output_tail": pos["output"][-1500:],
        }

    try:
        mutated = inject_negative_control(original_text, bare_name)
        src_path.write_text(mutated, encoding="utf-8")
        neg = _run_kani_once(repo_dir, resolved_kani_harness, kani_timeout_sec, exact=use_exact)
    finally:
        src_path.write_text(original_text, encoding="utf-8")

    neg_ok = (neg["rc"] != 0) and (
        "VERIFICATION:- FAILED" in neg["output"] or "fv-negative-control" in neg["output"]
    )
    peak_rss = max(pos["peak_rss_mb"], neg["peak_rss_mb"])

    return {
        "verified": bool(pos_ok and neg_ok),
        "harness_name": bare_name,
        "kani_harness": resolved_kani_harness,
        "source_relpath": source_relpath,
        "integrity": integrity,
        "kani_seconds": pos["seconds"],
        "peak_rss_mb": peak_rss,
        "neg_control_passed": bool(neg_ok),
        "neg_control_seconds": neg["seconds"],
        "upstream_commit": upstream_commit,
        "kani_commit": kani_commit,
        "error": "" if neg_ok else "negative control did not fail as expected",
        "output_tail": (pos["output"][-600:] + "\n---\n" + neg["output"][-600:]) if not neg_ok else "",
    }


def _load_ledger(companion_dir: Path) -> list[dict[str, Any]]:
    ledger_path = companion_dir / "ledger.jsonl"
    if not ledger_path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in ledger_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        rows.append(json.loads(line))
    return rows


def render_scoreboard(companion_dir: Path) -> str:
    """Regenerate README.md scoreboard block from ledger.jsonl."""
    rows = _load_ledger(companion_dir)
    by_harness: dict[str, dict[str, Any]] = {}
    for row in rows:
        name = str(row.get("harness_name") or "").strip()
        if name:
            by_harness[name] = row

    unique_rows = list(by_harness.values())
    harnesses_count = len(unique_rows)
    unsafe_fns = {
        (str(r.get("crate") or ""), str(r.get("target_fn") or ""))
        for r in unique_rows
        if r.get("is_unsafe")
    }
    challenges = {str(r.get("challenge_issue") or "") for r in unique_rows if r.get("challenge_issue")}

    block_lines = [
        SCOREBOARD_START,
        f"- **Harnesses proved safe:** {harnesses_count}",
        f"- **Unsafe functions covered:** {len(unsafe_fns)}",
        f"- **Challenges touched:** {len(challenges)}",
    ]
    if unique_rows:
        block_lines.extend(
            [
                "",
                "| Date | Challenge | Crate::Fn | Harness | Unsafe | Kani (s) | Peak RSS (MB) |",
                "|---|---|---|---|---|---|---|",
            ]
        )
        for r in unique_rows[-20:][::-1]:
            ch = r.get("challenge_issue", "")
            fn_label = f"`{r.get('crate', '')}::{r.get('target_fn', '')}`"
            block_lines.append(
                f"| {r.get('date', '')} | #{ch} | {fn_label} | `{r.get('harness_name', '')}` | "
                f"{'yes' if r.get('is_unsafe') else 'no'} | {r.get('kani_seconds', 0)} | {r.get('peak_rss_mb', 0)} |"
            )
    block_lines.append(SCOREBOARD_END)
    block = "\n".join(block_lines)

    readme_path = companion_dir / "README.md"
    if readme_path.exists():
        text = readme_path.read_text(encoding="utf-8")
        pattern = re.compile(re.escape(SCOREBOARD_START) + r".*?" + re.escape(SCOREBOARD_END), re.S)
        if pattern.search(text):
            new_text = pattern.sub(block, text)
        else:
            new_text = text.rstrip() + "\n\n" + block + "\n"
        readme_path.write_text(new_text, encoding="utf-8")
    return block


def record_verified_proof(
    companion_dir: Path,
    receipt: dict[str, Any],
    patch_diff: str,
    meta: dict[str, Any],
) -> Path:
    """Persist verified patch + receipt into companion repo and update deduped ledger + scoreboard."""
    if not receipt.get("verified"):
        raise ValueError("refusing to record unverified receipt")

    challenge_issue = str(meta["challenge_issue"])
    harness_name = str(meta["harness_name"])
    bundle_dir = companion_dir / "proofs" / f"challenge-{challenge_issue}" / harness_name
    bundle_dir.mkdir(parents=True, exist_ok=True)

    patch_path = bundle_dir / "patch.diff"
    receipt_path = bundle_dir / "receipt.json"
    patch_path.write_text(patch_diff, encoding="utf-8")
    receipt_path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")

    rel_patch = str(patch_path.relative_to(companion_dir))
    entry = {
        "date": str(meta.get("date") or dt.date.today().isoformat()),
        "challenge_issue": challenge_issue,
        "crate": str(meta["crate"]),
        "target_fn": str(meta["target_fn"]),
        "is_unsafe": bool(meta.get("is_unsafe", False)),
        "harness_name": harness_name,
        "patch_path": rel_patch,
        "kani_seconds": float(receipt.get("kani_seconds") or 0.0),
        "peak_rss_mb": float(receipt.get("peak_rss_mb") or 0.0),
        "neg_control_passed": bool(receipt.get("neg_control_passed", False)),
        "upstream_pr_status": "companion_only",
    }

    rows = _load_ledger(companion_dir)
    if not any(r.get("harness_name") == harness_name for r in rows):
        rows.append(entry)
        ledger_path = companion_dir / "ledger.jsonl"
        ledger_path.write_text(
            "".join(json.dumps(r) + "\n" for r in rows),
            encoding="utf-8",
        )

    render_scoreboard(companion_dir)
    return bundle_dir


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="FV verification gate & companion ledger tool")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_check = sub.add_parser("check-diff")
    p_check.add_argument("--diff-file", default="-")

    p_ver = sub.add_parser("verify-harness")
    p_ver.add_argument("--repo", required=True)
    p_ver.add_argument("--file", required=True)
    p_ver.add_argument("--harness", required=True)
    p_ver.add_argument("--kani-harness", default="")
    p_ver.add_argument("--challenge", required=True)
    p_ver.add_argument("--crate", required=True)
    p_ver.add_argument("--target-fn", required=True)
    p_ver.add_argument("--unsafe", choices=("true", "false"), default="true")
    p_ver.add_argument("--timeout-sec", type=int, default=900)
    p_ver.add_argument("--out-dir", default="")

    p_rec = sub.add_parser("record-proof")
    p_rec.add_argument("--companion", required=True)
    p_rec.add_argument("--bundle", required=True)

    p_sb = sub.add_parser("render-scoreboard")
    p_sb.add_argument("--companion", required=True)

    args = ap.parse_args(argv)

    if args.cmd == "check-diff":
        text = sys.stdin.read() if args.diff_file == "-" else Path(args.diff_file).read_text(encoding="utf-8")
        res = check_patch_integrity(text)
        print(json.dumps(res, indent=2))
        return 0 if res["ok"] else 1

    if args.cmd == "verify-harness":
        repo_dir = Path(args.repo)
        bare_name = args.harness.split("::")[-1]
        receipt = verify_harness_with_kani(
            repo_dir,
            args.file,
            args.harness,
            kani_timeout_sec=args.timeout_sec,
            kani_harness=args.kani_harness,
        )
        print(json.dumps(receipt, indent=2))
        if receipt["verified"] and args.out_dir:
            out_dir = Path(args.out_dir)
            out_dir.mkdir(parents=True, exist_ok=True)
            diff_text = subprocess.run(
                ["git", "-C", str(repo_dir), "diff", "--", "library/"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            bundle = {
                "receipt": receipt,
                "patch_diff": diff_text,
                "meta": {
                    "date": dt.date.today().isoformat(),
                    "challenge_issue": str(args.challenge),
                    "crate": str(args.crate),
                    "target_fn": str(args.target_fn),
                    "is_unsafe": args.unsafe == "true",
                    "harness_name": bare_name,
                },
            }
            bundle_path = out_dir / f"{bare_name}.bundle.json"
            bundle_path.write_text(json.dumps(bundle, indent=2) + "\n", encoding="utf-8")
        return 0 if receipt["verified"] else 1

    if args.cmd == "record-proof":
        bundle = json.loads(Path(args.bundle).read_text(encoding="utf-8"))
        out = record_verified_proof(
            Path(args.companion),
            bundle["receipt"],
            bundle["patch_diff"],
            bundle["meta"],
        )
        print(str(out))
        return 0

    if args.cmd == "render-scoreboard":
        print(render_scoreboard(Path(args.companion)))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())

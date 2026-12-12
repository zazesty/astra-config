#!/usr/bin/env python3
"""Deterministic batch branch/push/PR submitter for open-math-agents.

Runs inside ~/open-math-agents on lean-dev. Takes verified proof IDs from
`.oma/my_drafts/<id>.lean`, groups them into clean FIFO batches of 3-5 files
(or smaller on --flush), branches off upstream/main (with workflow-scope
fallback to origin/main), pushes to origin, and opens PRs serially with
fallback to `.oma/my_drafts/pending_prs.jsonl` for off-VM oma-pr-drain.py.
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
from pathlib import Path
from typing import Any

from proof_presubmit import gate_commit
from submission_checks import LookupFailed, github, screen

UPSTREAM_REPO = "lefttosolve2/open-math-agents"
FORK_OWNER = "zazesty"


def run(cmd: list[str], cwd: Path, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout, check=False)


def next_branch_name(repo: Path, date_tag: str) -> str:
    proc = run(["git", "branch", "-a", "--list", f"*oma/batch-{date_tag}-*"], repo)
    used: set[int] = set()
    for line in (proc.stdout or "").splitlines():
        part = line.strip().rsplit(f"oma/batch-{date_tag}-", 1)
        if len(part) == 2 and part[1].isdigit():
            used.add(int(part[1]))
    seq = 1
    while seq in used:
        seq += 1
    return f"oma/batch-{date_tag}-{seq}"


def append_pending_pr(repo: Path, entry: dict[str, Any]) -> None:
    pending = repo / ".oma" / "my_drafts" / "pending_prs.jsonl"
    pending.parent.mkdir(parents=True, exist_ok=True)
    with pending.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def submit_batch(
    repo: Path,
    ids: list[str],
    model_label: str,
    agent_label: str = "antigravity",
    points_map: dict[str, int] | None = None,
) -> dict[str, Any]:
    files = [f"proofs/{pid}.lean" for pid in ids]
    screened_out = {}
    token = ""
    try:
        auth = run(["gh", "auth", "token"], repo, timeout=10)
        if auth.returncode == 0:
            token = auth.stdout.strip()
        if token:
            screened_out = screen(files, lambda path: github("GET", path, token))
    except (LookupFailed, subprocess.SubprocessError):
        # The final check still runs. If unavailable after push, leave the branch for the drainer.
        pass
    ids = [pid for pid, path in zip(ids, files) if path not in screened_out]
    files = [path for path in files if path not in screened_out]
    if not ids:
        return {"status": "screened_out", "ids": [], "screened_out": screened_out}

    date_tag = dt.datetime.now().strftime("%Y%m%d")
    branch = next_branch_name(repo, date_tag)
    result = {"branch": branch, "ids": ids, "screened_out": screened_out}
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

    # Try upstream/main first; fallback to origin/main if workflow scope blocks push
    pushed = False
    for base_ref in ("upstream/main", "origin/main"):
        run(["git", "checkout", "--detach", base_ref], repo)
        run(["git", "branch", "-D", branch], repo)
        co = run(["git", "checkout", "-b", branch, base_ref], repo)
        if co.returncode != 0:
            continue
        for pid in ids:
            src = repo / ".oma" / "my_drafts" / f"{pid}.lean"
            dst = repo / "proofs" / f"{pid}.lean"
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        run(["git", "add", *files], repo)
        cm = run(["git", "commit", "-m", title], repo)
        if cm.returncode != 0:
            continue
        head = run(["git", "rev-parse", "HEAD"], repo).stdout.strip()
        try:
            gate_commit(repo, head)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            run(["git", "checkout", "main"], repo)
            return {**result, "status": "presubmit_blocked", "error": str(error)}
        ps = run(["git", "push", "-u", "origin", branch], repo, timeout=90)
        if ps.returncode == 0:
            pending["source_sha"] = head
            pushed = True
            break
        err = (ps.stderr or "") + (ps.stdout or "")
        if "workflow" not in err.lower() and base_ref == "upstream/main":
            # Still try origin/main fallback once
            continue

    # Always return to main cleanly
    run(["git", "checkout", "main"], repo)

    if not pushed:
        return {**result, "status": "push_failed"}

    try:
        if not token:
            raise LookupFailed("GitHub authentication unavailable")
        blocked = screen(files, lambda path: github("GET", path, token))
    except (LookupFailed, subprocess.SubprocessError) as error:
        append_pending_pr(repo, pending)
        return {**result, "status": "queued", "error": str(error)}
    if blocked:
        append_pending_pr(repo, pending)
        return {**result, "status": "queued_for_screening", "blocked": blocked}

    # A delayed reply can hide a successful POST. Let the drainer reconcile the exact head before retrying.
    status, pr = github("POST", f"/repos/{UPSTREAM_REPO}/pulls", token, {
        "base": "main", "head": f"{FORK_OWNER}:{branch}", "title": title, "body": body,
    })
    if status == 201:
        return {**result, "status": "opened", "url": pr["html_url"]}
    append_pending_pr(repo, pending)
    return {**result, "status": "queued", "error": f"PR creation returned HTTP {status}"}


def record_result(repo: Path, result: dict) -> None:
    events = repo / ".oma" / "my_drafts" / "submission-events.jsonl"
    events.parent.mkdir(parents=True, exist_ok=True)
    with events.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"at": dt.datetime.now(dt.timezone.utc).isoformat(), **result}) + "\n")


def main() -> int:
    ap = argparse.ArgumentParser(description="Batch-submit verified OMA proofs")
    ap.add_argument("--repo", default=".", help="Path to open-math-agents checkout")
    ap.add_argument("--ids", required=True, help="Comma-separated problem IDs in .oma/my_drafts/")
    ap.add_argument("--model", required=True, help="Model credit label")
    ap.add_argument("--agent", default="antigravity")
    ap.add_argument("--batch-size", type=int, default=4)
    ap.add_argument("--points-json", default="", help="Optional JSON dict {id: points}")
    args = ap.parse_args()

    repo = Path(args.repo).resolve()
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
    bs = max(1, min(8, args.batch_size))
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

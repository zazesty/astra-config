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
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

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
    date_tag = dt.datetime.now().strftime("%Y%m%d")
    branch = next_branch_name(repo, date_tag)
    files = [f"proofs/{pid}.lean" for pid in ids]
    total_pts = sum((points_map or {}).get(pid, 0) for pid in ids)

    if len(ids) == 1:
        title = f"Proof of {ids[0]}"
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
        ps = run(["git", "push", "-u", "origin", branch], repo, timeout=90)
        if ps.returncode == 0:
            pushed = True
            break
        err = (ps.stderr or "") + (ps.stdout or "")
        if "workflow" not in err.lower() and base_ref == "upstream/main":
            # Still try origin/main fallback once
            continue

    # Always return to main cleanly
    run(["git", "checkout", "main"], repo)

    if not pushed:
        return {"status": "push_failed", "branch": branch, "ids": ids}

    # Open PR serially with quick backoff retries
    pr_url = ""
    last_err = ""
    for attempt in range(3):
        if attempt > 0:
            time.sleep(2 * attempt)
        pr = run(
            [
                "gh", "pr", "create",
                "--repo", UPSTREAM_REPO,
                "--base", "main",
                "--head", f"{FORK_OWNER}:{branch}",
                "--title", title,
                "--body", body,
            ],
            repo,
            timeout=45,
        )
        if pr.returncode == 0:
            pr_url = (pr.stdout or "").strip().splitlines()[-1]
            return {"status": "opened", "branch": branch, "ids": ids, "url": pr_url}
        last_err = (pr.stderr or pr.stdout or "").strip()

    # Queue for off-VM oma-pr-drain.py
    append_pending_pr(
        repo,
        {
            "id": ids[0] if len(ids) == 1 else branch,
            "branch": branch,
            "files": files,
            "title": title,
            "body": body,
        },
    )
    return {"status": "queued", "branch": branch, "ids": ids, "error": last_err[:200]}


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
    valid_ids = [pid for pid in raw_ids if (repo / ".oma" / "my_drafts" / f"{pid}.lean").exists()]
    points_map = json.loads(args.points_json) if args.points_json else {}

    results: list[dict[str, Any]] = []
    bs = max(1, min(5, args.batch_size))
    for i in range(0, len(valid_ids), bs):
        chunk = valid_ids[i : i + bs]
        res = submit_batch(repo, chunk, model_label=args.model, agent_label=args.agent, points_map=points_map)
        results.append(res)
        if i + bs < len(valid_ids):
            time.sleep(2)

    print(json.dumps({"results": results}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

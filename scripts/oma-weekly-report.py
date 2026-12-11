#!/usr/bin/env python3
"""One-shot / on-demand weekly summary email for Azure lean-dev / open-math-agents.

Usage:
  oma-weekly-report.py [--dry-run] [--since YYYY-MM-DD]
"""
import argparse
import datetime as dt
import glob
import json
import os
import re
import subprocess
import sys
import urllib.request

LOG_DIR = "/root/.local/state/oma-nightly"
NOTIFY_EMAIL = "/root/astra-config/scripts/notify-email.sh"

TS_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2})\]\s*(.*)$")


def parse_log(path):
    date_str = os.path.basename(path).replace(".log", "")
    text = open(path, errors="replace").read()
    lines = text.splitlines()

    timeout_err = "invalid time interval" in text
    ssh_err = "SSH to lean-dev did not come up" in text
    deallocated = "Deallocate complete" in text

    launch_ts = None
    exit_ts = None
    exit_code = None
    for line in lines:
        m = TS_RE.match(line)
        if not m:
            continue
        ts_s, msg = m.group(1), m.group(2)
        ts = dt.datetime.fromisoformat(ts_s)
        if msg.startswith("Launching agy"):
            launch_ts = ts
        elif msg.startswith("agy exited with code"):
            exit_ts = ts
            cm = re.search(r"code\s+(\d+)", msg)
            if cm:
                exit_code = int(cm.group(1))

    dur_sec = None
    if launch_ts and exit_ts:
        dur_sec = max(0.0, (exit_ts - launch_ts).total_seconds())

    # Extract any PR links or summary mentions
    pr_refs = sorted(set(re.findall(r"https://github\.com/lefttosolve2/open-math-agents/pull/\d+", text)))
    return {
        "date": date_str,
        "path": path,
        "timeout_err": timeout_err,
        "ssh_err": ssh_err,
        "deallocated": deallocated,
        "exit_code": exit_code,
        "dur_sec": dur_sec,
        "pr_refs": pr_refs,
    }


def fetch_github_prs():
    url = "https://api.github.com/search/issues?q=repo:lefttosolve2/open-math-agents+is:pr+author:zazesty&per_page=100"
    req = urllib.request.Request(url, headers={"User-Agent": "astra-oma-weekly-report"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.load(r)
    except Exception as e:
        return None, str(e)

    prs = []
    for it in data.get("items", []):
        merged_at = (it.get("pull_request") or {}).get("merged_at")
        state = "merged" if merged_at else it.get("state", "unknown")
        prs.append({
            "number": it["number"],
            "state": state,
            "created_at": it["created_at"][:10],
            "merged_at": merged_at[:10] if merged_at else None,
            "title": it["title"],
        })
    prs.sort(key=lambda x: x["number"], reverse=True)
    return prs, None


def build_report(since_date, calibration_min_free=None):
    log_paths = sorted(glob.glob(os.path.join(LOG_DIR, "*.log")))
    runs = [parse_log(p) for p in log_paths if os.path.basename(p).replace(".log", "") >= since_date]

    timeout_failures = [r for r in runs if r["timeout_err"]]
    real_runs = [r for r in runs if not r["timeout_err"] and (r["dur_sec"] or 0) >= 60]

    prs, gh_err = fetch_github_prs()

    lines = []
    # 1. Timeout fix status (headline)
    if timeout_failures:
        lines.append("ALERT: The timeout fix DID NOT WORK.")
        lines.append(
            f"GNU timeout still failed with 'invalid time interval' on {len(timeout_failures)} run(s): "
            + ", ".join(r["date"] for r in timeout_failures)
        )
    elif not runs:
        lines.append(f"ALERT: No oma-nightly logs found since {since_date}. Check oma-nightly.timer.")
    elif not real_runs:
        lines.append(
            f"WARNING: Timeout syntax error is gone, but 0 of {len(runs)} runs completed >1 min of agy work."
        )
    else:
        lines.append(
            f"Timeout fix status: WORKING ({len(real_runs)}/{len(runs)} nightly runs launched agy cleanly since {since_date})."
        )
    lines.append("")

    # 2. GitHub PR summary
    lines.append("=== open-math-agents PRs (@zazesty) ===")
    if gh_err:
        lines.append(f"(GitHub API error: {gh_err})")
    else:
        total = len(prs)
        merged = [p for p in prs if p["state"] == "merged"]
        opened = [p for p in prs if p["state"] == "open"]
        closed = [p for p in prs if p["state"] == "closed"]
        new_prs = [p for p in prs if p["created_at"] >= since_date]
        new_merged = [p for p in merged if (p["merged_at"] or "") >= since_date]

        lines.append(
            f"- All-time: {total} PRs ({len(merged)} merged, {len(opened)} open, {len(closed)} closed)"
        )
        lines.append(
            f"- Since {since_date}: {len(new_prs)} new PR(s) opened, {len(new_merged)} merged"
        )
        if new_prs:
            for p in new_prs[:15]:
                lines.append(f"  - #{p['number']} [{p['state']}] {p['created_at']} {p['title']}")
            if len(new_prs) > 15:
                lines.append(f"  ... and {len(new_prs) - 15} more")

    if calibration_min_free is not None:
        lines.append("")
        lines.append("This is a one-time email for calibration purposes.")
        lines.append(
            f"Please confirm your weekly usage has at least {calibration_min_free}% free "
            "- if so, do nothing; else decrease oma-nightly run durations."
        )

    subject = "Azure lean-dev / OMA weekly summary"
    if timeout_failures or (runs and not real_runs):
        subject += " [ACTION NEEDED: nightly runs failed]"
    elif real_runs:
        subject += f" ({len(real_runs)} runs)"

    return subject, "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="Print email instead of sending")
    ap.add_argument("--since", default="2026-12-04", help="Start date YYYY-MM-DD (inclusive)")
    ap.add_argument(
        "--calibration-min-free",
        type=int,
        default=None,
        help="Append one-time calibration reminder checking for at least N%% weekly quota free",
    )
    args = ap.parse_args()

    subject, body = build_report(args.since, calibration_min_free=args.calibration_min_free)
    if args.dry_run:
        print(f"SUBJECT: {subject}\n")
        print(body)
        return 0

    proc = subprocess.run([NOTIFY_EMAIL, subject], input=body, text=True)
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main())

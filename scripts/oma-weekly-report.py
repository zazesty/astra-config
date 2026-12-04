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
BRAIN_DIR = "/root/.gemini/antigravity-cli/brain"
NOTIFY_EMAIL = "/root/astra-config/scripts/notify-email.sh"

# Calibration from Nov 30 - Dec 1 manual OMA runs:
# ~3.05h active OMA work (~577 steps) consumed ~20-24% of weekly AI Pro quota
# (~6.5% - 8.0% per active hour).
PCT_PER_HOUR_LOW = 6.5
PCT_PER_HOUR_HIGH = 8.0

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


def bucket_label(mid_pct):
    if mid_pct < 5:
        return "virtually none (<5%)"
    if mid_pct < 18:
        return "roughly an eighth (~10-15%)"
    if mid_pct < 35:
        return "roughly a quarter (~25%)"
    if mid_pct < 65:
        return "roughly half (~50%)"
    if mid_pct < 85:
        return "roughly three-quarters (~75%)"
    return "near or over 100% (likely hitting weekly cap)"


def build_report(since_date):
    log_paths = sorted(glob.glob(os.path.join(LOG_DIR, "*.log")))
    runs = [parse_log(p) for p in log_paths if os.path.basename(p).replace(".log", "") >= since_date]

    timeout_failures = [r for r in runs if r["timeout_err"]]
    zero_or_failed = [
        r for r in runs
        if r["timeout_err"] or r["ssh_err"] or r["exit_code"] not in (0, 124) or (r["dur_sec"] or 0) < 60
    ]
    real_runs = [r for r in runs if not r["timeout_err"] and (r["dur_sec"] or 0) >= 60]

    total_hours = sum((r["dur_sec"] or 0) for r in real_runs) / 3600.0
    avg_hours = (total_hours / len(real_runs)) if real_runs else 0.0

    # Estimated quota usage over observed period and projected 7-night weekly burn
    obs_low = total_hours * PCT_PER_HOUR_LOW
    obs_high = total_hours * PCT_PER_HOUR_HIGH
    obs_mid = (obs_low + obs_high) / 2.0

    per_night_low = avg_hours * PCT_PER_HOUR_LOW
    per_night_high = avg_hours * PCT_PER_HOUR_HIGH
    wk_low = per_night_low * 7.0
    wk_high = per_night_high * 7.0
    wk_mid = (wk_low + wk_high) / 2.0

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

    # 2. Weekly AI Pro plan usage estimate
    lines.append("=== Estimated AI Pro Weekly Plan Usage ===")
    if real_runs:
        lines.append(
            f"- Observed active agy runtime ({since_date}..today): {total_hours:.2f}h across {len(real_runs)} run(s) (avg {avg_hours:.2f}h/night)"
        )
        lines.append(
            f"- Estimated quota used so far this period: ~{obs_low:.0f}%-{obs_high:.0f}% ({bucket_label(obs_mid)})"
        )
        lines.append(
            f"- Per-night estimate: ~{per_night_low:.0f}%-{per_night_high:.0f}%/night"
        )
        lines.append(
            f"- Projected 7-night weekly burn rate: ~{wk_low:.0f}%-{wk_high:.0f}%/week ({bucket_label(wk_mid)})"
        )
        lines.append(
            "  (Calibrated from Nov 30-Dec 1 baseline: ~3.05h active OMA work ~= 20-24% weekly quota; "
            "compare against your actual remaining % in agy.)"
        )
    else:
        lines.append("- Estimated quota used by oma-nightly: ~0% (no completed agy runs).")
    lines.append("")

    # 3. Nightly run breakdown
    lines.append(f"=== Nightly Runs Since {since_date} ===")
    if not runs:
        lines.append("(none)")
    else:
        for r in runs:
            dur_m = (r["dur_sec"] / 60.0) if r["dur_sec"] is not None else 0.0
            flags = []
            if r["timeout_err"]:
                flags.append("TIMEOUT_SYNTAX_ERR")
            if r["ssh_err"]:
                flags.append("SSH_FAIL")
            if not r["deallocated"]:
                flags.append("DEALLOC_NOT_CONFIRMED")
            flag_s = (" [" + ", ".join(flags) + "]") if flags else ""
            pr_s = f" | PRs in log: {len(r['pr_refs'])}" if r["pr_refs"] else ""
            lines.append(f"- {r['date']}: {dur_m:.1f}m, exit={r['exit_code']}{pr_s}{flag_s}")
    lines.append("")

    # 4. GitHub PR summary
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

    subject = "Azure lean-dev / OMA weekly summary"
    if timeout_failures or (runs and not real_runs):
        subject += " [ACTION NEEDED: nightly runs failed]"
    elif real_runs:
        subject += f" ({len(real_runs)} runs, ~{obs_low:.0f}-{obs_high:.0f}% est. weekly quota)"

    return subject, "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="Print email instead of sending")
    ap.add_argument("--since", default="2026-12-04", help="Start date YYYY-MM-DD (inclusive)")
    args = ap.parse_args()

    subject, body = build_report(args.since)
    if args.dry_run:
        print(f"SUBJECT: {subject}\n")
        print(body)
        return 0

    proc = subprocess.run([NOTIFY_EMAIL, subject], input=body, text=True)
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main())

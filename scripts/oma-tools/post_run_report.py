#!/usr/bin/env python3
"""Daily 08:00 PT post-run evaluator & morning Photon report for oma-nightly.

Reads ~/.local/state/oma-nightly/YYYY-MM-DD.log and sends a concise 08:00 PT
Photon summary with last night's proof count (est. ~32 pts/proof) and current
live ranking from lefttosolve.com/contributors (noting it may lag recent merges):
  - Solved >= 1: quiet 1-line Photon summary + current rank.
  - Solved == 0: parks a deduped P1 standing todo and sends a 1-line morning
    Photon status with current rank.
  - Hard failure: parks a deduped P1 standing todo + sends 1-line Photon alert.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any

from submission_outcomes import log_outcomes
from tidy_superseded_prs import tidy_open_prs

LOG_DIR = Path.home() / ".local" / "state" / "oma-nightly"
STANDING_TODOS = Path("/root/astra-config/scripts/standing-todos.sh")
TODOS_JSON = Path.home() / ".local" / "state" / "astra" / "standing-todos.json"
BUDGET_BOT_ROOT = Path("/root/astra-config/budget-bot")

SUMMARY_RE = re.compile(
    r"SUMMARY:\s*total_solved=(\d+)\s+total_pts=(\d+)\s*\|\s*"
    r"prepass=([^|]+)\|\s*hydrogen=([^|]+)\|\s*neon=(.+)$"
)
NEON_SUMMARY_RE = re.compile(
    r"SUMMARY:\s*total_solved=(\d+)\s+total_pts=(\d+)\s*\|\s*(.+)$"
)


def parse_log(log_path: Path) -> dict[str, Any]:
    if not log_path.exists():
        return {"status": "hard_failure", "reason": f"missing log {log_path.name}"}
    text = log_path.read_text(encoding="utf-8", errors="replace")
    if "error: Individual quota reached" in text:
        return {"status": "hard_failure", "reason": "Neon individual quota reached (429)"}
    if "OMA_ABORT no confirmed full-problem check" in text:
        return {"status": "hard_failure", "reason": "No confirmed full-problem Lean check within five minutes"}
    lines = text.splitlines()
    for line in reversed(lines):
        m = SUMMARY_RE.search(line)
        if m:
            return {
                "status": "ok",
                "solved": int(m.group(1)),
                "pts": int(m.group(2)),
                "detail": f"prepass {m.group(3).strip()}, Hydrogen {m.group(4).strip()}, Neon {m.group(5).strip()}",
            }
        m2 = NEON_SUMMARY_RE.search(line)
        if m2:
            what_happened = ""
            for raw in reversed(lines):
                wm = re.search(r"\*\*What happened:\*\*\s*(.+)$", raw)
                if wm:
                    what_happened = " ".join(wm.group(1).split())
                    break
            return {
                "status": "ok",
                "solved": int(m2.group(1)),
                "pts": int(m2.group(2)),
                "detail": m2.group(3).strip(),
                "what_happened": what_happened,
            }
    if "ERROR: SSH to lean-dev did not come up" in text:
        return {"status": "hard_failure", "reason": "SSH to lean-dev timed out"}
    if "Traceback (most recent call last)" in text:
        return {"status": "hard_failure", "reason": "orchestrator crashed (traceback in log)"}
    # Fallback for pure-Neon runs that hit print-timeout before printing SUMMARY
    if re.search(r"agy exited with code (0|3)\b", text):
        pr_urls = sorted(set(re.findall(r"https://github\.com/lefttosolve2/open-math-agents/pull/\d+", text)))
        return {
            "status": "ok",
            "solved": len(pr_urls),
            "pts": 0,
            "detail": f"pure-Neon (no SUMMARY line; {len(pr_urls)} PR URL(s) in log)",
        }
    return {"status": "hard_failure", "reason": "no SUMMARY line in nightly log"}


def list_open_oma_todo_ids(author_only: bool = False) -> list[str]:
    if not TODOS_JSON.exists():
        return []
    ids: list[str] = []
    try:
        data = json.loads(TODOS_JSON.read_text(encoding="utf-8"))
        items = data.get("items", data) if isinstance(data, dict) else data
        for item in items:
            if not isinstance(item, dict) or item.get("status") != "open":
                continue
            title = str(item.get("title", "")).lower()
            if "oma-nightly" not in title and "oma nightly" not in title:
                continue
            if author_only and str(item.get("author", "")).strip().lower() != "oma-nightly":
                continue
            tid = str(item.get("id", "")).strip()
            if tid:
                ids.append(tid)
    except Exception:
        pass
    return ids


def has_open_oma_todo() -> bool:
    return bool(list_open_oma_todo_ids(author_only=False))


def close_open_oma_todos(date_str: str, solved: int, dry_run: bool = False) -> list[str]:
    """Auto-close open oma-nightly-authored failure/0-solved todos once a run solves proofs."""
    ids = list_open_oma_todo_ids(author_only=True)
    if not ids:
        return []
    results: list[str] = []
    note = f"Auto-closed by oma-post-run: {date_str} run solved {solved} proof(s)."
    for tid in ids:
        cmd = [str(STANDING_TODOS), "done", tid, "--note", note]
        if dry_run:
            results.append(f"dry_run_close_todo:{tid}")
            continue
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20, check=False)
        if proc.returncode == 0:
            results.append(f"closed_todo:{tid}")
        else:
            results.append(f"close_todo_error:{tid}:{proc.stderr.strip()[:120]}")
    return results


def add_standing_todo(title: str, next_action: str, priority: int, dry_run: bool = False) -> str:
    if has_open_oma_todo():
        return "deduped_existing_open_todo"
    cmd = [
        str(STANDING_TODOS), "add",
        title,
        "--author", "oma-nightly",
        "--owner", "agent",
        "--priority", str(priority),
        "--next", next_action,
    ]
    if dry_run:
        return f"dry_run_todo: P{priority} {title}"
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20, check=False)
    if proc.returncode == 0:
        return f"added_todo:{proc.stdout.strip()}"
    return f"todo_error:{proc.stderr.strip()[:120]}"


def send_photon(text: str, dry_run: bool = False) -> str:
    if dry_run:
        return f"dry_run_photon: {text}"
    sys.path.insert(0, str(BUDGET_BOT_ROOT))
    from budget_bot.photon_asks import send_photon_text  # type: ignore

    ok, detail = send_photon_text(text)
    return f"photon_ok:{detail}" if ok else f"photon_err:{detail}"


def fetch_leaderboard_rank() -> str:
    """Fetch live rank/points for zazesty from lefttosolve.com/contributors."""
    try:
        req = urllib.request.Request(
            "https://lefttosolve.com/contributors",
            headers={"User-Agent": "astra-oma-post-run"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            html = resp.read().decode("utf-8", errors="replace")
        m = re.search(
            r'\\?"rank\\?"\s*:\s*(\d+)\s*,\s*\\?"handle\\?"\s*:\s*\\?"zazesty\\?".*?\\?"points\\?"\s*:\s*(\d+)',
            html,
            re.I | re.S,
        )
        if m:
            return f"rank {m.group(1)}/500, {m.group(2)} pts (may lag recent merges)"
    except Exception:
        pass
    return "rank unavailable"


def evaluate_and_report(date_str: str, dry_run: bool = False) -> dict[str, Any]:
    log_path = LOG_DIR / f"{date_str}.log"
    if not log_path.exists():
        return {"date": date_str, "parsed": {"status": "skipped", "reason": "no nightly run log"}, "actions": []}
    res = parse_log(log_path)
    if res["status"] == "ok" and log_path.exists():
        from validation_recap import model_seconds, published_files
        text = log_path.read_text(errors="replace")
        seconds = model_seconds(text)
        published = published_files(log_path, text)
        if seconds and published is not None and "OMA_FIRST_CHECK confirmed" in text:
            res["solved"] = len(published)
            res["detail"] = f"{len(published) * 3600 / seconds:.1f} published proofs/hour including wrap-up"
    rank_str = fetch_leaderboard_rank()
    actions: list[str] = []

    if res["status"] == "hard_failure":
        reason = res["reason"]
        msg = f"OMA nightly ({date_str}) failed: {reason} | {rank_str}. Check {log_path}."
        actions.append(
            add_standing_todo(
                title=f"Investigate oma-nightly failure ({date_str})",
                next_action=f"Check {log_path} ({reason}) and fix oma-nightly/oma-tools before next 00:30 PT run.",
                priority=1,
                dry_run=dry_run,
            )
        )
        actions.append(send_photon(msg, dry_run=dry_run))
    elif res["solved"] >= 1:
        actions.extend(close_open_oma_todos(date_str, res["solved"], dry_run=dry_run))
        msg = (
            f"OMA nightly ({date_str}): {res['solved']} proofs reported by the run — "
            f"{res['detail']} | {rank_str}."
        )
        actions.append(send_photon(msg, dry_run=dry_run))
    else:
        # Flag consecutive zero-proof nights in the recap.
        d = dt.date.fromisoformat(date_str)
        prev_log = LOG_DIR / f"{(d - dt.timedelta(days=1)).isoformat()}.log"
        prev = parse_log(prev_log) if prev_log.exists() else {"status": "none"}
        two_zeros = prev.get("status") == "ok" and prev.get("solved", 1) == 0
        actions.append(
            add_standing_todo(
                title=f"Rework oma-nightly targeting (0 solved on {date_str})",
                next_action=(
                    f"Inspect {log_path} ({res['detail']}). "
                    "Review ~/oma-kaizen/PLAYBOOK.md and targeting strategy to improve yield."
                ),
                priority=1,
                dry_run=dry_run,
            )
        )
        suffix = " (2nd zero-night, P1 todo parked)" if two_zeros else ""
        note = (res.get("what_happened") or res.get("detail") or "").strip()
        if len(note) > 160:
            note = note[:157].rstrip() + "..."
        note_part = f" — {note}" if note else ""
        actions.append(
            send_photon(
                f"OMA nightly ({date_str}): 0 proofs{suffix}{note_part} | {rank_str}.",
                dry_run=dry_run,
            )
        )

    try:
        outcomes = log_outcomes(LOG_DIR / "submission-outcomes.jsonl", date_str, rank_str, dry_run=dry_run)
        tracking = {
            "cohort": outcomes["cohorts"].get(date_str),
            "open_rejections": outcomes.get("open_rejections"),
            "errors": outcomes["errors"],
        }
    except (OSError, ValueError) as error:
        tracking = {"errors": [str(error)]}
    try:
        tidy = tidy_open_prs(dry_run=dry_run)
    except Exception as error:
        tidy = {"errors": [str(error)]}
    report = {"date": date_str, "parsed": res, "rank": rank_str, "actions": actions, "tracking": tracking, "tidy": tidy}
    if log_path.exists():
        for line in reversed(log_path.read_text(encoding="utf-8", errors="replace").splitlines()):
            if line.startswith("OMA_TIMING "):
                try:
                    report["timing"] = json.loads(line.removeprefix("OMA_TIMING "))
                except ValueError:
                    continue
                break
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description="Daily 08:00 PT OMA post-run report")
    ap.add_argument("--date", default=dt.date.today().isoformat(), help="YYYY-MM-DD log date")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    out = evaluate_and_report(args.date, dry_run=args.dry_run)
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

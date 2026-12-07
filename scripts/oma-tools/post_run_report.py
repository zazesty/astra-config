#!/usr/bin/env python3
"""Daily 16:00 PT post-run evaluator for oma-nightly.

Reads ~/.local/state/oma-nightly/YYYY-MM-DD.log and applies the 3-way feedback rule:
  - Solved >= 1 (went well): sends a quiet 1-line Photon summary.
  - Solved == 0 (healthy run, 0 hits): parks a deduped P2 standing todo on zaz-astra
    (no Photon ping unless 2+ consecutive nights hit 0 solved -> P1 + Photon).
  - Hard failure (missing log / boot or SSH error / crash without SUMMARY):
    parks a deduped P1 standing todo + sends a 1-line Photon alert.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

LOG_DIR = Path.home() / ".local" / "state" / "oma-nightly"
STANDING_TODOS = Path("/root/astra-config/scripts/standing-todos.sh")
TODOS_JSON = Path.home() / ".local" / "state" / "astra" / "standing-todos.json"
BUDGET_BOT_ROOT = Path("/root/astra-config/budget-bot")

SUMMARY_RE = re.compile(
    r"SUMMARY:\s*total_solved=(\d+)\s+total_pts=(\d+)\s*\|\s*"
    r"prepass=([^|]+)\|\s*hydrogen=([^|]+)\|\s*neon=(.+)$"
)


def parse_log(log_path: Path) -> dict[str, Any]:
    if not log_path.exists():
        return {"status": "hard_failure", "reason": f"missing log {log_path.name}"}
    text = log_path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    for line in reversed(lines):
        m = SUMMARY_RE.search(line)
        if m:
            return {
                "status": "ok",
                "solved": int(m.group(1)),
                "pts": int(m.group(2)),
                "prepass": m.group(3).strip(),
                "hydrogen": m.group(4).strip(),
                "neon": m.group(5).strip(),
            }
    if "ERROR: SSH to lean-dev did not come up" in text:
        return {"status": "hard_failure", "reason": "SSH to lean-dev timed out"}
    if "Traceback (most recent call last)" in text:
        return {"status": "hard_failure", "reason": "orchestrator crashed (traceback in log)"}
    return {"status": "hard_failure", "reason": "no SUMMARY line in nightly log"}


def has_open_oma_todo() -> bool:
    if not TODOS_JSON.exists():
        return False
    try:
        data = json.loads(TODOS_JSON.read_text(encoding="utf-8"))
        items = data.get("items", data) if isinstance(data, dict) else data
        for item in items:
            if isinstance(item, dict) and item.get("status") == "open":
                title = str(item.get("title", "")).lower()
                if "oma-nightly" in title or "oma nightly" in title:
                    return True
    except Exception:
        pass
    return False


def add_standing_todo(title: str, next_action: str, priority: int, dry_run: bool = False) -> str:
    if has_open_oma_todo():
        return "deduped_existing_open_todo"
    cmd = [
        str(STANDING_TODOS), "add",
        "--author", "oma-nightly",
        "--owner", "agent",
        "--priority", str(priority),
        "--next", next_action,
        title,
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


def evaluate_and_report(date_str: str, dry_run: bool = False) -> dict[str, Any]:
    log_path = LOG_DIR / f"{date_str}.log"
    res = parse_log(log_path)
    actions: list[str] = []

    if res["status"] == "hard_failure":
        reason = res["reason"]
        msg = f"OMA nightly ({date_str}) failed: {reason}. Check {log_path}."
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
        msg = (
            f"OMA nightly ({date_str}): +{res['solved']} proofs (+{res['pts']} pts) — "
            f"prepass {res['prepass']}, Hydrogen {res['hydrogen']}, Neon {res['neon']}."
        )
        actions.append(send_photon(msg, dry_run=dry_run))
    else:
        # 0 solved on a healthy run; check yesterday too
        d = dt.date.fromisoformat(date_str)
        prev_log = LOG_DIR / f"{(d - dt.timedelta(days=1)).isoformat()}.log"
        prev = parse_log(prev_log) if prev_log.exists() else {"status": "none"}
        two_zeros = prev.get("status") == "ok" and prev.get("solved", 1) == 0
        pri = 1 if two_zeros else 2
        actions.append(
            add_standing_todo(
                title=f"Rework oma-nightly targeting (0 solved on {date_str})",
                next_action=(
                    f"Inspect {log_path} (prepass {res['prepass']}, Hydrogen {res['hydrogen']}, Neon {res['neon']}). "
                    "Adjust scanner/prepass/model selection to improve yield."
                ),
                priority=pri,
                dry_run=dry_run,
            )
        )
        if two_zeros:
            actions.append(
                send_photon(
                    f"OMA nightly ({date_str}): 0 proofs for 2 consecutive nights — P1 todo parked on zaz-astra.",
                    dry_run=dry_run,
                )
            )

    return {"date": date_str, "parsed": res, "actions": actions}


def main() -> int:
    ap = argparse.ArgumentParser(description="Daily 16:00 PT OMA post-run report")
    ap.add_argument("--date", default=dt.date.today().isoformat(), help="YYYY-MM-DD log date")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    out = evaluate_and_report(args.date, dry_run=args.dry_run)
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

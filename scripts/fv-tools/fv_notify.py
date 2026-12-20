#!/usr/bin/env python3
"""fv_notify.py — Photon pilot recaps, auto-pause zero-streak guard, and weekly summary emails."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

DEFAULT_CONFIG = {
    "notify_mode": "photon",
    "auto_pause_zero_streak": 5,
}
DEFAULT_COMPANION = Path("/root/rust-std-kani-proofs")
NOTIFY_EMAIL = Path("/root/astra-config/scripts/notify-email.sh")


def state_dir() -> Path:
    return Path(os.environ.get("FV_STATE_DIR") or "/root/.local/state/fv-nightly")


def load_config(sdir: Path | None = None) -> dict[str, Any]:
    base = sdir or state_dir()
    base.mkdir(parents=True, exist_ok=True)
    cfg_path = base / "config.json"
    if not cfg_path.exists():
        cfg_path.write_text(json.dumps(DEFAULT_CONFIG, indent=2) + "\n", encoding="utf-8")
        return dict(DEFAULT_CONFIG)
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    out = dict(DEFAULT_CONFIG)
    out.update(data)
    return out


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def send_photon(text: str, dry_run: bool = False) -> tuple[bool, str]:
    if dry_run:
        return True, f"dry_run:{text}"
    bb = "/root/astra-config/budget-bot"
    if bb not in sys.path:
        sys.path.insert(0, bb)
    from budget_bot.photon_asks import send_photon_text  # type: ignore

    return send_photon_text(text)


def send_email(subject: str, body: str, dry_run: bool = False) -> int:
    if dry_run:
        print(f"SUBJECT: {subject}\n\n{body}")
        return 0
    proc = subprocess.run([str(NOTIFY_EMAIL), subject], input=body, text=True, check=False)
    return proc.returncode


def record_run(
    *,
    status: str,
    mode: str,
    proofs: int,
    unsafe_fns: int,
    runtime_sec: float,
    peak_rss_mb: float,
    summary: str,
    commit_url: str = "",
    detail: str = "",
    dry_run: bool = False,
) -> dict[str, Any]:
    sdir = state_dir()
    cfg = load_config(sdir)
    runs_path = sdir / "runs.jsonl"

    row = {
        "ts": dt.datetime.now(dt.timezone.utc).isoformat(),
        "date": dt.date.today().isoformat(),
        "status": status,
        "mode": mode,
        "proofs": int(proofs),
        "unsafe_fns": int(unsafe_fns),
        "runtime_sec": round(float(runtime_sec), 1),
        "peak_rss_mb": round(float(peak_rss_mb), 1),
        "summary": summary,
        "commit_url": commit_url,
        "detail": detail,
    }
    with runs_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")

    actions: list[str] = []
    if mode == "pilot" or cfg.get("notify_mode") == "photon":
        mins = round(float(runtime_sec) / 60.0, 1)
        msg = (
            f"FV {mode}: {status} | proofs={proofs} (unsafe={unsafe_fns}) | "
            f"{mins}m | peak {round(float(peak_rss_mb))}MB | {summary}"
        )
        if commit_url:
            msg += f" | {commit_url}"
        ok, info = send_photon(msg, dry_run=dry_run)
        actions.append(f"photon:{'ok' if ok else 'err'}:{info}")

    streak_limit = int(cfg.get("auto_pause_zero_streak") or 5)
    if mode == "nightly" and streak_limit > 0:
        nightly_runs = [r for r in _load_jsonl(runs_path) if r.get("mode") == "nightly"]
        if len(nightly_runs) >= streak_limit:
            tail = nightly_runs[-streak_limit:]
            if all(int(r.get("proofs") or 0) == 0 for r in tail):
                if not dry_run:
                    subprocess.run(
                        ["systemctl", "disable", "--now", "fv-nightly.timer"],
                        check=False,
                    )
                subject = f"FV Nightly Auto-Paused ({streak_limit} zero-proof runs)"
                body = (
                    f"fv-nightly.timer was automatically disabled after {streak_limit} consecutive "
                    "nightly runs produced 0 verified proofs.\n\n"
                    "Recent runs:\n"
                    + "\n".join(
                        f"- {r.get('date')} [{r.get('status')}] {r.get('summary')}" for r in tail
                    )
                    + "\n"
                )
                send_email(subject, body, dry_run=dry_run)
                actions.append("auto_paused")

    return {"recorded": row, "actions": actions}


def build_weekly_report(companion_dir: Path, days: int = 7) -> tuple[str, str]:
    cutoff = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    ledger_rows = _load_jsonl(companion_dir / "ledger.jsonl")
    by_harness: dict[str, dict[str, Any]] = {}
    for r in ledger_rows:
        h = str(r.get("harness_name") or "").strip()
        if h:
            by_harness[h] = r
    unique = list(by_harness.values())
    week_proofs = [r for r in unique if str(r.get("date") or "") >= cutoff]

    total_harnesses = len(unique)
    week_harnesses = len(week_proofs)
    total_unsafe = len(
        {(r.get("crate"), r.get("target_fn")) for r in unique if r.get("is_unsafe")}
    )
    week_unsafe = len(
        {(r.get("crate"), r.get("target_fn")) for r in week_proofs if r.get("is_unsafe")}
    )

    runs = [r for r in _load_jsonl(state_dir() / "runs.jsonl") if str(r.get("date") or "") >= cutoff]
    ok_runs = sum(1 for r in runs if r.get("status") == "ok")
    avg_min = (
        round(sum(float(r.get("runtime_sec") or 0.0) for r in runs) / len(runs) / 60.0, 1)
        if runs
        else 0.0
    )
    max_rss = round(max((float(r.get("peak_rss_mb") or 0.0) for r in runs), default=0.0), 1)

    subject = f"FV Weekly Summary: {total_harnesses} harnesses proved safe (+{week_harnesses})"
    lines = [
        f"Harnesses proved safe: {total_harnesses} (+{week_harnesses} this week)",
        f"Unsafe functions covered: {total_unsafe} (+{week_unsafe} this week)",
        f"Nightly health: {ok_runs}/{len(runs)} runs clean, avg {avg_min}m, max RSS {max_rss}MB",
        "",
    ]
    if week_proofs:
        lines.append("Proofs landed this week:")
        for p in week_proofs:
            lines.append(
                f"- #{p.get('challenge_issue')} {p.get('crate')}::{p.get('target_fn')} "
                f"({p.get('harness_name')}, {p.get('kani_seconds')}s)"
            )
    else:
        lines.append("No new proofs landed this week.")
    return subject, "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="FV notification & weekly summary helper")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_rec = sub.add_parser("record-run")
    p_rec.add_argument("--status", choices=("ok", "failed", "timeout"), required=True)
    p_rec.add_argument("--mode", choices=("pilot", "nightly"), required=True)
    p_rec.add_argument("--proofs", type=int, required=True)
    p_rec.add_argument("--unsafe-fns", type=int, default=0)
    p_rec.add_argument("--runtime-sec", type=float, default=0.0)
    p_rec.add_argument("--peak-rss-mb", type=float, default=0.0)
    p_rec.add_argument("--summary", required=True)
    p_rec.add_argument("--commit-url", default="")
    p_rec.add_argument("--detail", default="")
    p_rec.add_argument("--dry-run", action="store_true")

    p_wk = sub.add_parser("weekly-report")
    p_wk.add_argument("--companion", default=str(DEFAULT_COMPANION))
    p_wk.add_argument("--days", type=int, default=7)
    p_wk.add_argument("--dry-run", action="store_true")
    p_wk.add_argument("--force", action="store_true")

    args = ap.parse_args(argv)
    if args.cmd == "record-run":
        res = record_run(
            status=args.status,
            mode=args.mode,
            proofs=args.proofs,
            unsafe_fns=args.unsafe_fns,
            runtime_sec=args.runtime_sec,
            peak_rss_mb=args.peak_rss_mb,
            summary=args.summary,
            commit_url=args.commit_url,
            detail=args.detail,
            dry_run=args.dry_run,
        )
        print(json.dumps(res))
        return 0

    if args.cmd == "weekly-report":
        cfg = load_config()
        if cfg.get("notify_mode") == "photon" and not args.force and not args.dry_run:
            print("fv_notify: skipping weekly-report (notify_mode=photon)")
            return 0
        subject, body = build_weekly_report(Path(args.companion), days=args.days)
        return send_email(subject, body, dry_run=args.dry_run)

    return 2


if __name__ == "__main__":
    raise SystemExit(main())

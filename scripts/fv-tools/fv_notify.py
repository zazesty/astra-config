#!/usr/bin/env python3
"""fv_notify.py — Photon pilot recaps, auto-pause zero-streak guard, and weekly summary emails."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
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
AGY_WRAPPER = Path("/root/astra-config/scripts/agy-wrapper.sh")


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
                if cfg.get("notify_mode") not in ("silent", "off", "none"):
                    send_email(subject, body, dry_run=dry_run)
                actions.append("auto_paused")

    esc_from = str(cfg.get("auto_escalate_from") or "").strip()
    esc_to = str(cfg.get("auto_escalate_to") or "").strip()
    esc_streak = int(cfg.get("auto_escalate_streak") or 0)
    esc_min_proofs = int(cfg.get("auto_escalate_min_proofs") or 0)
    if (
        mode == "nightly"
        and esc_from
        and esc_to
        and esc_from != esc_to
        and esc_streak > 0
        and esc_min_proofs > 0
        and str(cfg.get("agy_model") or "") == esc_from
    ):
        ok_nightly = [
            r
            for r in _load_jsonl(runs_path)
            if r.get("mode") == "nightly" and r.get("status") == "ok"
        ]
        if len(ok_nightly) >= esc_streak:
            tail = ok_nightly[-esc_streak:]
            if all(int(r.get("proofs") or 0) < esc_min_proofs for r in tail):
                if not dry_run:
                    cfg_path = sdir / "config.json"
                    raw_cfg = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}
                    raw_cfg["agy_model"] = esc_to
                    cfg_path.write_text(json.dumps(raw_cfg, indent=2) + "\n", encoding="utf-8")
                actions.append(f"auto_escalated:{esc_from}->{esc_to}")

    pause_model = str(cfg.get("auto_pause_low_model") or "").strip()
    pause_streak = int(cfg.get("auto_pause_low_streak") or 0)
    pause_min_proofs = int(cfg.get("auto_pause_low_min_proofs") or 0)
    if (
        mode == "nightly"
        and "auto_paused" not in actions
        and pause_model
        and pause_streak > 0
        and pause_min_proofs > 0
        and str(cfg.get("agy_model") or "") == pause_model
    ):
        ok_nightly = [
            r
            for r in _load_jsonl(runs_path)
            if r.get("mode") == "nightly" and r.get("status") == "ok"
        ]
        if len(ok_nightly) >= pause_streak:
            tail = ok_nightly[-pause_streak:]
            if all(int(r.get("proofs") or 0) < pause_min_proofs for r in tail):
                if not dry_run:
                    subprocess.run(
                        ["systemctl", "disable", "--now", "fv-nightly.timer"],
                        check=False,
                    )
                subject = (
                    f"FV Nightly Auto-Paused ({pause_model}: "
                    f"{pause_streak} low-yield runs <{pause_min_proofs} proofs)"
                )
                body = (
                    f"fv-nightly.timer was automatically disabled after {pause_streak} consecutive "
                    f"clean nightly runs on {pause_model} produced fewer than {pause_min_proofs} "
                    "verified proofs.\n\n"
                    "Recent runs:\n"
                    + "\n".join(
                        f"- {r.get('date')} [{r.get('status')}] proofs={r.get('proofs')} {r.get('summary')}"
                        for r in tail
                    )
                    + "\n"
                )
                if cfg.get("notify_mode") not in ("silent", "off", "none"):
                    send_email(subject, body, dry_run=dry_run)
                actions.append("auto_paused_low_yield")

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


def parse_agy_usage(text: str) -> dict[str, Any]:
    """Parse `agy usage` table for Gemini Models weekly & 5-hour remaining percentages + reset time."""
    from zoneinfo import ZoneInfo

    weekly: int | None = None
    five_hour: int | None = None
    hours_to_reset: float | None = None
    for raw in text.splitlines():
        line = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", raw)
        if "Gemini Models" not in line:
            continue
        m_pct = re.search(r"(\d+)\s*%", line)
        if not m_pct:
            continue
        pct = int(m_pct.group(1))
        if "Weekly Limit Remaining" in line:
            weekly = pct
            m_iso = re.search(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)", line)
            m_ts = re.search(r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})\s+(?:PST|PDT)", line)
            try:
                if m_iso:
                    reset_dt = dt.datetime.strptime(m_iso.group(1), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
                    now_dt = dt.datetime.now(dt.timezone.utc)
                    hours_to_reset = round((reset_dt - now_dt).total_seconds() / 3600.0, 2)
                elif m_ts:
                    tz = ZoneInfo("America/Los_Angeles")
                    reset_dt = dt.datetime.strptime(m_ts.group(1), "%Y-%m-%d %H:%M").replace(tzinfo=tz)
                    now_dt = dt.datetime.now(tz)
                    hours_to_reset = round((reset_dt - now_dt).total_seconds() / 3600.0, 2)
            except Exception:
                pass
        elif "Five Hour Limit Remaining" in line:
            five_hour = pct
    return {
        "weekly_remaining": weekly,
        "five_hour_remaining": five_hour,
        "hours_to_weekly_reset": hours_to_reset,
    }


def check_quota(
    *,
    start_weekly: int | None = None,
    usage_text: str | None = None,
) -> dict[str, Any]:
    """Check whether Gemini quota permits another cycle under config.json caps.

    Overtime rule: when <24h remain before weekly reset and weekly_remaining > 30%,
    relax weekly_floor to 30% and lift nightly_max_burn (while keeping five_hour_floor).
    """
    cfg = load_config()
    weekly_floor = int(cfg.get("weekly_min_remaining_pct", 72))
    five_hour_floor = int(cfg.get("five_hour_min_remaining_pct", 20))
    nightly_max_burn = int(cfg.get("nightly_max_burn_pct", 4))
    overtime_floor = int(cfg.get("overtime_weekly_min_remaining_pct", 30))

    if usage_text is None:
        try:
            proc = subprocess.run(
                [str(AGY_WRAPPER), "usage"],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            usage_text = (proc.stdout or "") + "\n" + (proc.stderr or "")
        except Exception as exc:
            return {"ok": False, "reason": f"usage_cmd_error:{exc}"}

    parsed = parse_agy_usage(usage_text)
    weekly = parsed["weekly_remaining"]
    five_hour = parsed["five_hour_remaining"]
    hours_to_reset = parsed.get("hours_to_weekly_reset")
    if weekly is None or five_hour is None:
        return {
            "ok": False,
            "reason": "usage_parse_failed",
            "weekly_remaining": weekly,
            "five_hour_remaining": five_hour,
        }

    overtime = bool(hours_to_reset is not None and 0 < hours_to_reset <= 24.0 and weekly > overtime_floor)
    eff_weekly_floor = overtime_floor if overtime else weekly_floor
    burned_tonight = (start_weekly - weekly) if start_weekly is not None else 0
    out: dict[str, Any] = {
        "ok": True,
        "reason": "ok_overtime" if overtime else "ok",
        "overtime": overtime,
        "hours_to_weekly_reset": hours_to_reset,
        "weekly_remaining": weekly,
        "five_hour_remaining": five_hour,
        "burned_tonight": burned_tonight,
        "weekly_floor": eff_weekly_floor,
        "five_hour_floor": five_hour_floor,
        "nightly_max_burn": 0 if overtime else nightly_max_burn,
    }
    if weekly <= eff_weekly_floor:
        out["ok"] = False
        out["reason"] = f"weekly_floor_reached({weekly}%<={eff_weekly_floor}%)"
    elif five_hour <= five_hour_floor:
        out["ok"] = False
        out["reason"] = f"five_hour_floor_reached({five_hour}%<={five_hour_floor}%)"
    elif not overtime and start_weekly is not None and nightly_max_burn > 0 and burned_tonight >= nightly_max_burn:
        out["ok"] = False
        out["reason"] = f"nightly_burn_cap_reached({burned_tonight}%>={nightly_max_burn}%)"
    return out


def check_backlog(
    *,
    companion_dir: Path | None = None,
) -> dict[str, Any]:
    """Compute effective nightly_max_hours from unsubmitted companion_only backlog with hysteresis."""
    sdir = state_dir()
    cfg = load_config(sdir)
    comp = companion_dir or DEFAULT_COMPANION
    rows = _load_jsonl(comp / "ledger.jsonl")
    by_h: dict[str, dict[str, Any]] = {}
    for r in rows:
        h = str(r.get("harness_name") or "").strip()
        if h:
            by_h[h] = r
    backlog = sum(
        1
        for r in by_h.values()
        if str(r.get("upstream_pr_status") or "companion_only") == "companion_only"
    )

    full_hours = float(cfg.get("nightly_max_hours", 3))
    cruise_at = int(cfg.get("backlog_cruise_at", 200))
    drip_at = int(cfg.get("backlog_drip_at", 600))
    pause_at = int(cfg.get("backlog_pause_at", 800))
    resume_below = int(cfg.get("backlog_resume_below", 600))

    state_path = sdir / "backlog-state.json"
    paused = False
    if state_path.exists():
        try:
            paused = bool(json.loads(state_path.read_text(encoding="utf-8")).get("paused", False))
        except Exception:
            paused = False

    if paused:
        if backlog < resume_below:
            paused = False
    elif pause_at > 0 and backlog >= pause_at:
        paused = True

    sdir.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({"paused": paused, "backlog": backlog}, indent=2) + "\n", encoding="utf-8")

    if paused:
        return {
            "ok": False,
            "backlog": backlog,
            "effective_hours": 0.0,
            "tier": "paused",
            "reason": f"backlog_paused({backlog}>={pause_at},resume<{resume_below})",
        }
    if drip_at > 0 and backlog >= drip_at:
        eff = min(full_hours, 0.5)
        tier = "drip"
    elif cruise_at > 0 and backlog >= cruise_at:
        eff = min(full_hours, 1.5)
        tier = "cruise"
    else:
        eff = full_hours
        tier = "full"
    return {
        "ok": True,
        "backlog": backlog,
        "effective_hours": eff,
        "tier": tier,
        "reason": f"tier={tier}(backlog={backlog})",
    }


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

    p_q = sub.add_parser("check-quota")
    p_q.add_argument("--start-weekly", type=int, default=None)

    p_b = sub.add_parser("check-backlog")
    p_b.add_argument("--companion", default=str(DEFAULT_COMPANION))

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
        if load_config().get("notify_mode") in ("silent", "off", "none"):
            print("fv_notify: notify_mode=silent, skipping weekly email")
            return 0
        return send_email(subject, body, dry_run=args.dry_run)

    if args.cmd == "check-quota":
        res = check_quota(start_weekly=args.start_weekly)
        print(json.dumps(res))
        return 0 if res.get("ok") else 1

    if args.cmd == "check-backlog":
        res = check_backlog(companion_dir=Path(args.companion))
        print(json.dumps(res))
        return 0 if res.get("ok") else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())

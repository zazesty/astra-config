"""Morning recovery coaching buzzes via Photon when discretionary pace is over.

Auto-silences when discretionary pace <= 0 days ahead. Rotates across 6 distinct
short-form templates so consecutive days avoid habituation / banner blindness.
"""

from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .config import load_config, state_dir
from .models import Transaction
from .rules import (
    _txn_matches_any_bill_name,
    counts_as_spend,
    evaluate_budget,
    parse_ymd,
    reserve_matches_txn,
)
from .store import load_txns
from .templates import _round_half_away, money_dollars, pace_days_signed

ESSENTIAL_CATEGORIES = {
    "gas",
    "groceries / food",
    "utilities & phone",
    "insurance",
    "transportation",
    "medical & health",
}

FORMAT_COUNT = 6


def recovery_state_path() -> Path:
    return state_dir() / "recovery_coach.json"


def load_recovery_state() -> dict[str, Any]:
    p = recovery_state_path()
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_recovery_state(state: dict[str, Any]) -> None:
    p = recovery_state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    os.replace(tmp, p)


def is_discretionary_txn(
    tx: Transaction,
    bills: list[dict[str, Any]] | None,
    reserves: list[dict[str, Any]] | None,
    *,
    exclude_pending: bool = True,
) -> bool:
    """True for non-essential, non-bill, non-reserve spend outflows."""
    if tx.amount_cents <= 0 or not counts_as_spend(tx, exclude_pending=exclude_pending):
        return False
    cat = (tx.category or "").strip().lower()
    if cat in ESSENTIAL_CATEGORIES:
        return False
    if reserves and any(
        isinstance(r, dict)
        and (int(r.get("monthly_cents") or 0) > 0 or int(r.get("rolling_avg_months") or 0) > 0)
        and reserve_matches_txn(r, tx)
        for r in reserves
    ):
        return False
    if bills and _txn_matches_any_bill_name(tx, bills):
        return False
    return True


def discretionary_streak_and_week(
    txns: list[Transaction],
    cfg: dict[str, Any],
    as_of: date,
    *,
    max_lookback: int = 30,
) -> tuple[int, int]:
    """Return (clean_streak_days, trailing_7d_discretionary_cents).

    clean_streak_days counts consecutive completed days before as_of with $0
    discretionary spend (0 if as_of itself already has discretionary spend).
    """
    exclude_pending = bool(cfg.get("exclude_pending", True))
    bills = cfg.get("bills") or []
    reserves = cfg.get("reserves") or []
    disc_days: set[date] = set()
    week_start = as_of - timedelta(days=6)
    week_cents = 0
    for t in txns:
        if not is_discretionary_txn(t, bills, reserves, exclude_pending=exclude_pending):
            continue
        d = parse_ymd(t.date)
        if week_start <= d <= as_of:
            week_cents += int(t.amount_cents)
        if as_of - timedelta(days=max_lookback) <= d <= as_of:
            disc_days.add(d)
    if as_of in disc_days:
        return 0, week_cents
    streak = 0
    for offset in range(1, max_lookback + 1):
        if (as_of - timedelta(days=offset)) in disc_days:
            break
        streak += 1
    return streak, week_cents


def format_recovery_message(
    *,
    format_idx: int,
    disc_days: int,
    head_days: int,
    clean_streak: int,
    week_disc_cents: int,
    prev_disc_days: int | None = None,
) -> str:
    """Render one of 6 concise anti-habituation coaching messages."""
    idx = format_idx % FORMAT_COUNT
    horizon = min(disc_days, 5)
    horizon_unit = "day" if horizon == 1 else "days"
    disc_unit = "day" if disc_days == 1 else "days"
    delta_tail = ""
    if prev_disc_days is not None and disc_days < prev_disc_days:
        drop = prev_disc_days - disc_days
        delta_tail = f" Down {drop}d since yesterday."

    if idx == 0:
        return (
            f"Tighten your belt for {horizon} {horizon_unit} — discretionary is "
            f"{disc_days} {disc_unit} ahead. Park any online buys on the buy list for 24h."
        )
    if idx == 1:
        extra = f" (headline +{head_days}d)" if head_days != disc_days else ""
        return (
            f"Hold off on discretionary spend for now — discretionary is +{disc_days}d{extra}. "
            "Essentials and bills only today."
        )
    if idx == 2:
        if clean_streak >= 1:
            return (
                f"Day {clean_streak} clean discretionary streak — protect it today "
                f"(discretionary +{disc_days}d).{delta_tail}"
            )
        return (
            f"Fresh start today: aim for a $0 discretionary day "
            f"(discretionary +{disc_days}d).{delta_tail}"
        )
    if idx == 3:
        return (
            f"Recovery check: {money_dollars(week_disc_cents)} discretionary in the last 7d "
            f"(pace +{disc_days}d). Keep today at $0."
        )
    if idx == 4:
        return (
            f"Discretionary is +{disc_days}d ahead. If an impulse buy pops up today, "
            "park it on the buy list and wait 24h."
        )
    next_days = max(0, disc_days - 1)
    return (
        f"Stick to essentials today — a $0 day pulls discretionary pace from "
        f"+{disc_days}d toward +{next_days}d.{delta_tail}"
    )


def run_recovery_coach(
    *,
    as_of: date | None = None,
    dry_run: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Evaluate discretionary pace and send one morning Photon buzz if in recovery."""
    cfg = load_config()
    txns = load_txns()
    tz = ZoneInfo(cfg.get("timezone") or "America/Los_Angeles")
    ref = as_of or datetime.now(tz).date()

    snap = evaluate_budget(txns, cfg, as_of=ref, period_kind="rolling_30d")
    head_days = pace_days_signed(snap)
    if snap.discretionary_days_off_pace is not None:
        disc_days = _round_half_away(float(snap.discretionary_days_off_pace))
    else:
        disc_days = head_days

    state = load_recovery_state()
    if disc_days <= 0:
        if state.get("in_recovery") and not state.get("cleared_celebrated"):
            win_msg = "Back on pace — morning recovery buzzes are off. Clean reset."
            if dry_run:
                return {
                    "status": "dry_run_cleared",
                    "as_of": ref.isoformat(),
                    "disc_days": disc_days,
                    "head_days": head_days,
                    "message": win_msg,
                }
            from .photon_asks import send_photon_text

            ok, detail = send_photon_text(win_msg)
            if not ok:
                return {
                    "status": "send_failed",
                    "as_of": ref.isoformat(),
                    "detail": detail,
                    "message": win_msg,
                }
            save_recovery_state(
                {
                    **state,
                    "in_recovery": False,
                    "cleared_celebrated": True,
                    "cleared_date": ref.isoformat(),
                    "last_disc_days": disc_days,
                    "last_head_days": head_days,
                    "last_message": win_msg,
                }
            )
            return {
                "status": "sent_cleared",
                "as_of": ref.isoformat(),
                "disc_days": disc_days,
                "head_days": head_days,
                "message": win_msg,
            }
        return {
            "status": "silent_on_pace",
            "as_of": ref.isoformat(),
            "disc_days": disc_days,
            "head_days": head_days,
        }

    if not force and state.get("last_sent_date") == ref.isoformat():
        return {
            "status": "skipped_dedup",
            "as_of": ref.isoformat(),
            "disc_days": disc_days,
            "head_days": head_days,
        }

    last_idx = state.get("last_format_idx")
    next_idx = (int(last_idx) + 1) % FORMAT_COUNT if isinstance(last_idx, int) else 0
    prev_disc = state.get("last_disc_days")
    prev_disc_int = int(prev_disc) if isinstance(prev_disc, int) else None
    streak, week_cents = discretionary_streak_and_week(txns, cfg, ref)

    message = format_recovery_message(
        format_idx=next_idx,
        disc_days=disc_days,
        head_days=head_days,
        clean_streak=streak,
        week_disc_cents=week_cents,
        prev_disc_days=prev_disc_int,
    )

    if dry_run:
        return {
            "status": "dry_run",
            "as_of": ref.isoformat(),
            "format_idx": next_idx,
            "disc_days": disc_days,
            "head_days": head_days,
            "clean_streak": streak,
            "week_disc_cents": week_cents,
            "message": message,
        }

    from .photon_asks import send_photon_text

    ok, detail = send_photon_text(message)
    if not ok:
        return {
            "status": "send_failed",
            "as_of": ref.isoformat(),
            "detail": detail,
            "message": message,
        }

    save_recovery_state(
        {
            "in_recovery": True,
            "cleared_celebrated": False,
            "last_sent_date": ref.isoformat(),
            "last_format_idx": next_idx,
            "last_disc_days": disc_days,
            "last_head_days": head_days,
            "last_message": message,
        }
    )
    return {
        "status": "sent",
        "as_of": ref.isoformat(),
        "format_idx": next_idx,
        "disc_days": disc_days,
        "head_days": head_days,
        "clean_streak": streak,
        "week_disc_cents": week_cents,
        "message": message,
    }

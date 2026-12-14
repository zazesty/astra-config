"""Email / console copy — direct, no-fluff."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .models import AlertEvent, Transaction
    from .rules import BudgetSnapshot


def money(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    c = abs(cents)
    return f"{sign}${c // 100:,}.{c % 100:02d}"


def money_dollars(cents: int) -> str:
    """Nearest whole dollar for short push copy."""
    sign = "-" if cents < 0 else ""
    d = int(round(abs(cents) / 100.0))
    return f"{sign}${d:,}"


def eom_leftover_subject(leftover_cents: int) -> str:
    return f"Budget Bot: you saved {money_dollars(leftover_cents)}"


def eom_leftover_body(
    snap: BudgetSnapshot,
    leftover_cents: int,
    pending_spend_count: int = 0,
) -> str:
    del pending_spend_count  # leftover already nets pending spend
    month = snap.period_start.strftime("%B")
    return f"{month} leftover is {money_dollars(leftover_cents)} saved, well done!\n"


def digest_subject(snap: BudgetSnapshot) -> str:
    left = money(snap.remaining_cents)
    hard = money(snap.hardcap_cents)
    return f"Budget Bot: {left} left of {hard} · day {snap.days_elapsed}/{snap.days_in_period}"


def digest_body(
    snap: BudgetSnapshot,
    new_txns: list[Transaction],
    flags: list[AlertEvent],
) -> str:
    lines = [
        f"Period: {snap.period_start.strftime('%Y-%m')} (day {snap.days_elapsed}/{snap.days_in_period})",
        f"Hardcap: {money(snap.hardcap_cents)} · Spent: {money(snap.spend_to_date)} · Left: {money(snap.remaining_cents)} · Pace: {snap.pace_ratio:.2f}×",
        f"Safe-to-spend: {money(snap.safe_to_spend_cents)} · Risk: {snap.risk}",
        "",
        "Top merchants this period:",
    ]
    if snap.top_merchants:
        for name, cents in snap.top_merchants:
            lines.append(f"  - {name}: {money(cents)}")
    else:
        lines.append("  (none)")

    lines.append("")
    lines.append("New spend since last run:")
    shown = [
        t
        for t in new_txns
        if t.amount_cents > 0 and not t.transfer and not t.pending and not t.excluded
    ]
    if shown:
        for t in sorted(shown, key=lambda x: (x.date, x.id)):
            lines.append(
                f"  - {t.date} {t.display_name()} {money(t.amount_cents)} [{t.category}]"
            )
    else:
        lines.append("  (none)")

    if flags:
        lines.append("")
        lines.append("Flags:")
        for f in flags:
            if f.kind == "digest":
                continue
            lines.append(f"  - [{f.kind}] {f.subject}")

    lines.append("")
    lines.append("— Budget Bot (rules, not a lecture)")
    return "\n".join(lines)


def hardcap_subject(breach: bool) -> str:
    return "Budget Bot: over the monthly cap" if breach else "Budget Bot: near pace"


def _period_day_label(snap: BudgetSnapshot) -> str:
    if getattr(snap, "period_kind", "calendar") == "rolling_30d":
        return f"rolling day {snap.days_elapsed} of {snap.days_in_period}"
    month = snap.period_start.strftime("%b")  # Aug — avoid "7/31" date ambiguity
    return f"{month} day {snap.days_elapsed} of {snap.days_in_period}"


def _allotted_cents(snap: BudgetSnapshot) -> int:
    days = max(snap.days_in_period, 1)
    return int(round(snap.hardcap_cents * (snap.days_elapsed / days)))


def _committed_phrase(snap: BudgetSnapshot) -> str:
    """Whole-dollar spent (+ bills if any) for push copy."""
    spent = money_dollars(snap.spend_to_date)
    bills = int(getattr(snap, "bills_reserved_cents", 0) or 0)
    if bills <= 0:
        return f"Spent {spent}"
    committed = money_dollars(
        int(getattr(snap, "committed_cents", 0) or (snap.spend_to_date + bills))
    )
    return (
        f"Committed {committed} "
        f"(spent {spent} + {money_dollars(bills)} bills)"
    )


def days_over_cap(spend_cents: int, hardcap_cents: int, days_in_period: int) -> float:
    """Overage / daily allotment. Independent of day-of-month.

    $210 over $1k in a 31-day month → 6.51 ≈ 7. Do not use days_off_pace.
    """
    if hardcap_cents <= 0 or days_in_period <= 0:
        return 0.0
    return (spend_cents - hardcap_cents) / (hardcap_cents / days_in_period)


def pace_days_signed(snap: BudgetSnapshot) -> int:
    """Whole pace-days for this snapshot's window. Same count over or under the cap."""
    return _round_half_away(_days_off_raw(snap))


def pace_action(snap: BudgetSnapshot) -> str:
    """Pace count only. Cap breach does not switch this to overage."""
    days = pace_days_signed(snap)
    if days >= 1:
        unit = "day" if days == 1 else "days"
        return f"{days} {unit} ahead of pace."
    if days <= -1:
        n = abs(days)
        unit = "day" if n == 1 else "days"
        return f"{n} {unit} under pace."
    return "On pace."


def hardcap_body(
    snap: BudgetSnapshot,
    breach: bool,
    merchants: list[str] | None = None,
) -> str:
    """Breach uses the same wording as the firm push. Photon is the rolling window.

    Pace/breach copy is numbers-only — no merchant names (locked 2026-08-27).
    The subject still says the cap broke. The day count does not change formula.
    """
    del merchants
    if not breach:
        return pace_body(snap, soft=True)
    return pace_body(snap)


def pace_subject(snap: BudgetSnapshot, *, soft: bool = False) -> str:
    if soft:
        return "Budget Bot: near pace"
    return f"Budget Bot: {_days_off_phrase(snap)}"


def _round_half_away(x: float) -> int:
    """0.5 → +1, -0.5 → -1 (not banker's rounding)."""
    if x > 0:
        return int(math.floor(x + 0.5))
    if x < 0:
        return int(math.ceil(x - 0.5))
    return 0


def _days_off_raw(snap: BudgetSnapshot) -> float:
    raw = float(getattr(snap, "days_off_pace", 0.0) or 0.0)
    # Prefer recomputing from committed if days_off missing/zero but pace off
    if abs(raw) < 0.05 and snap.hardcap_cents > 0 and snap.days_in_period > 0:
        committed = int(getattr(snap, "committed_cents", 0) or snap.spend_to_date)
        expected_day = (committed / snap.hardcap_cents) * snap.days_in_period
        raw = expected_day - snap.days_elapsed
    return raw


def _days_off_from_raw(raw: float) -> str:
    days = _round_half_away(raw)
    if days >= 1:
        unit = "day" if days == 1 else "days"
        return f"{days} {unit} ahead of pace"
    if days <= -1:
        n = abs(days)
        unit = "day" if n == 1 else "days"
        return f"{n} {unit} under pace"
    return "on pace"


def _days_off_phrase(snap: BudgetSnapshot) -> str:
    """Human days ahead/under pace (whole days, min 0 shown as on pace)."""
    return _days_off_from_raw(_days_off_raw(snap))


def pertinent_txn_line(names: list[str] | None) -> str:
    """'Pertinent txn: Cafe.' — unique names, first-seen order."""
    cleaned = [n.strip() for n in (names or []) if n and str(n).strip()]
    if not cleaned:
        return ""
    uniq = list(dict.fromkeys(cleaned))
    if len(uniq) == 1:
        return f"Pertinent txn: {uniq[0]}."
    return f"Pertinent txns: {', '.join(uniq)}."


def pace_body(
    snap: BudgetSnapshot,
    *,
    merchants: list[str] | None = None,
    soft: bool = False,
) -> str:
    """Pace push: days off (or near allotted). Soft keeps allotted dollars; firm does not.

    No merchant names on pace/breach (locked 2026-08-27).
    """
    del merchants
    if soft:
        allotted = money_dollars(_allotted_cents(snap))
        committed = money_dollars(
            int(getattr(snap, "committed_cents", 0) or snap.spend_to_date)
        )
        return (
            f"Spend pace is near allotted. "
            f"Committed {committed} versus {allotted} allotted.\n"
        )
    lines = [pace_action(snap)]
    disc = discretionary_pace_line(snap)
    if disc:
        lines.append(f"{disc}.")
    return "\n".join(lines) + "\n"


def cash_vs_bills_line(
    cash_cents: int | None,
    bills_cents: int,
    *,
    label: str | None = None,
) -> str:
    """Terse cash vs bills. Empty when no unpaid dues in the canned horizon."""
    if bills_cents <= 0 or cash_cents is None:
        return ""
    if cash_cents > bills_cents:
        op = ">"
    elif cash_cents < bills_cents:
        op = "<"
    else:
        op = "="
    core = f"{money_dollars(cash_cents)} cash {op} {money_dollars(bills_cents)} bills"
    if label:
        return f"{label}: {core}"
    return core


def cash_short_subject(
    cash_cents: int,
    bills_cents: int,
    *,
    label: str | None = None,
    extra_labels: list[str] | None = None,
) -> str:
    names = [x for x in [label, *(extra_labels or [])] if x]
    if len(names) >= 2:
        return f"Budget Bot: cash short at {' and '.join(names)}"
    if names:
        return (
            f"Budget Bot: {names[0]} {money_dollars(cash_cents)} cash < "
            f"{money_dollars(bills_cents)} bills"
        )
    return f"Budget Bot: {money_dollars(cash_cents)} cash < {money_dollars(bills_cents)} bills"


def cash_short_body(
    piles: list[tuple[str | None, int, int]] | None = None,
    *,
    cash_cents: int | None = None,
    bills_cents: int | None = None,
    label: str | None = None,
    horizon_days: int = 3,
) -> str:
    _ = horizon_days
    tail = "until they post."
    if piles:
        lines = [
            f"{cash_vs_bills_line(c, b, label=lab)} {tail}"
            for lab, c, b in piles
            if cash_vs_bills_line(c, b, label=lab)
        ]
        return ("\n".join(lines) + "\n") if lines else ""
    line = cash_vs_bills_line(cash_cents, int(bills_cents or 0), label=label)
    return f"{line} {tail}\n" if line else ""


def discretionary_pace_line(snap: BudgetSnapshot) -> str:
    """Second pace line excluding lumpy reserve shocks (steady-state reserve accrual)."""
    disc = getattr(snap, "discretionary_days_off_pace", None)
    if disc is None:
        return ""
    return f"Discretionary: {_days_off_from_raw(float(disc))}"


def budget_status_text(
    calendar_snap: BudgetSnapshot,
    rolling_snap: BudgetSnapshot,
    *,
    cash_cents: int | None = None,
    upcoming_bills_cents: int = 0,
    cash_piles: list[tuple[str | None, int, int]] | None = None,
    amount_asks: list[dict[str, Any]] | None = None,
) -> str:
    """Rolling pace sentence, plus discretionary pace when reserves are configured.

    Optional cash-vs-bills lines follow when unpaid dues are in the canned horizon.
    A subscription that jumped past the larger of $10 or 10% adds one ask line. No push.
    """
    del calendar_snap
    lines = [pace_action(rolling_snap).rstrip(".")]
    disc = discretionary_pace_line(rolling_snap)
    if disc:
        lines.append(disc)
    extra = cash_vs_bills_line(cash_cents, upcoming_bills_cents)
    if extra:
        lines.append(extra)
    for pile in cash_piles or []:
        lab, cash, due = pile[0], pile[1], pile[2]
        row = cash_vs_bills_line(cash, due, label=lab or None)
        if row:
            lines.append(row)
    for ask in amount_asks or []:
        name = str(ask.get("name") or "A bill").strip()
        posted = int(ask.get("posted_cents") or 0)
        old = int(ask.get("old_cents") or 0)
        when = str(ask.get("date") or "").strip()
        when_bit = f" on {when}" if when else ""
        lines.append(
            f"{name} posted {money(posted)}{when_bit}, up from {money(old)}. Move the reserve?"
        )
    return "\n".join(lines)


def anomaly_subject(category: str, amount_cents: int) -> str:
    return f"Budget Bot: unusual {category} {money_dollars(amount_cents)}"


def xai_month_subject(month_label: str, total_cents: int) -> str:
    return f"Budget Bot: {month_label} xAI is {money_dollars(total_cents)}"


def xai_month_body(month_label: str, total_cents: int, limit_cents: int) -> str:
    return (
        f"{month_label} xAI is {money_dollars(total_cents)}, "
        f"over {money_dollars(limit_cents)}.\n"
    )


def savings_drain_subject(month_label: str, withdrawn_cents: int) -> str:
    return f"Budget Bot: {month_label} savings withdrawals {money_dollars(withdrawn_cents)}"


def savings_drain_body(
    month_label: str, withdrawn_cents: int, budget_cents: int
) -> str:
    return (
        f"{month_label} net savings withdrawals hit {money_dollars(withdrawn_cents)}, "
        f"over your {money_dollars(budget_cents)} monthly budget.\n"
    )


def anomaly_body(category: str, amount_cents: int, prior_cents: int) -> str:
    return (
        f"Unusual {category} spend. "
        f"{money_dollars(amount_cents)} this month, "
        f"vs {money_dollars(prior_cents)} last month.\n"
    )


def reserves_text(reserves: list[dict[str, Any]]) -> str:
    """Format monthly sinking-fund reserves separately from regular bills/pace."""
    if not reserves:
        return "No monthly reserves configured."
    lines: list[str] = []
    for r in reserves:
        name = str(r.get("name") or r.get("id") or "Reserve")
        monthly = money(int(r.get("monthly_cents") or 0))
        accrued = money(int(r.get("accrued_cents") or 0))
        spent = money(int(r.get("spent_cents") or 0))
        balance = money(int(r.get("balance_cents") or 0))
        start = r.get("start_month") or "current"
        lines.append(
            f"{name}: {balance} balance ({monthly}/mo since {start}; accrued {accrued}, spent {spent})"
        )
    return "\n".join(lines)

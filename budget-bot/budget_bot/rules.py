"""Budget rules: hardcap, pace, safe-to-spend, anomalies. Pure functions."""

from __future__ import annotations

import calendar
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .models import AlertEvent, Transaction
from .balances import CU_PILE_LABELS, checking_cash_by_cu
from .transfers import is_opaque_mastermoney, looks_like_transfer
from .templates import (
    _round_half_away,
    anomaly_body,
    anomaly_subject,
    xai_month_body,
    xai_month_subject,
    savings_drain_body,
    savings_drain_subject,
    cash_short_body,
    cash_short_subject,
    digest_body,
    digest_subject,
    eom_leftover_body,
    eom_leftover_subject,
    hardcap_body,
    hardcap_subject,
    pace_body,
    pace_days_signed,
    pace_subject,
)


def parse_ymd(s: str) -> date:
    return date.fromisoformat(s[:10])


def month_end(as_of: date) -> date:
    """Last calendar day of as_of's month."""
    return date(as_of.year, as_of.month, calendar.monthrange(as_of.year, as_of.month)[1])


def prior_month_end(as_of: date) -> date:
    """Last day of the calendar month before as_of."""
    return date(as_of.year, as_of.month, 1) - timedelta(days=1)


def period_bounds(as_of: date, tz_name: str = "America/Los_Angeles") -> tuple[date, date, int, int]:
    """Calendar month: (period_start, period_end, days_in_period, days_elapsed 1-based)."""
    start = date(as_of.year, as_of.month, 1)
    end = month_end(as_of)
    days_in = end.day
    days_elapsed = min(max(as_of.day, 1), days_in)
    return start, end, days_in, days_elapsed


def period_bounds_rolling(
    as_of: date,
    past_days: int = 14,
    future_days: int = 8,
    *,
    half_past_days: int = 14,
    half_weight: float = 0.5,
) -> tuple[date, date, int, int]:
    """Tapered rolling window: 14 days back + today @ 100%, 14 further @ 50%, 7 ahead.

    future_days includes today, so 8 means 7 days strictly ahead.
    Calendar span: [as_of - (past_days + half_past_days), as_of + (future_days - 1)].
    days_elapsed and days_in are effective day-equivalents
    (15 + 14*0.5 = 22 elapsed, 22 + 7 = 29 in period).
    """
    if past_days < 0 or half_past_days < 0 or future_days < 1:
        raise ValueError("past_days >= 0, half_past_days >= 0, and future_days >= 1 required")
    if half_weight < 0.0 or half_weight > 1.0:
        raise ValueError("half_weight must be in [0, 1]")
    start = as_of - timedelta(days=past_days + half_past_days)
    end = as_of + timedelta(days=future_days - 1)
    eff_elapsed = float(past_days + 1) + float(half_past_days) * float(half_weight)
    eff_days_in = eff_elapsed + float(future_days - 1)
    return start, end, int(round(eff_days_in)), int(round(eff_elapsed))


def counts_as_spend(tx: Transaction, exclude_pending: bool = True) -> bool:
    """True if this txn is included in net spend (outflows add, refunds subtract).

    Transfers / excluded / pending (when exclude_pending) never count.
    True income (sales, payroll, check deposits) does not reduce spend.
    Merchant refunds and credit vouchers do — even if auto-review tagged them Income.
    A tax-book ruling overrides this. ``counts_as_spend`` on the ruling wins.
    """
    # A tax ruling wins over coach category and over the excluded flag.
    # A broken tax file yields no ruling, so spend falls back to the coach rules.
    from .tax import ruling_for

    ruling = ruling_for(tx.id)
    if ruling is not None:
        if exclude_pending and tx.pending:
            return False
        return ruling.counts_as_spend
    if tx.excluded or tx.transfer:
        return False
    if exclude_pending and tx.pending:
        return False
    if tx.amount_cents > 0:
        return True
    if tx.amount_cents < 0:
        if tx.looks_like_refund():
            return True
        cat = (tx.category or "").lower()
        return "income" not in cat
    return False


def spend_in_period(
    txns: list[Transaction],
    period_start: date,
    period_end: date,
    exclude_pending: bool = True,
) -> int:
    total = 0
    for t in txns:
        if not counts_as_spend(t, exclude_pending):
            continue
        d = parse_ymd(t.date)
        if period_start <= d <= period_end:
            total += t.amount_cents
    return total


# CA digital-goods / SaaS sales tax (from Jan 2027). Combined state+local
# is ~9.5–10.75%; "~10%" plus the usual $1 slop covers that without a
# global ±10% (which would let EFF $25.75 collide with US Mobile $27).
DEFAULT_SAAS_TAX_VARIANCE_PCT = 0.10
# Monthly → annual prepay. US Mobile $280/$27 ≈ 10.4×; SuperGrok $300/$30 = 10×
# (tax-inclusive annual ~11×). Not 12× list-price. Band excludes $33 SaaS tax.
ANNUAL_PREPAY_RATIO_MIN = 8.5
ANNUAL_PREPAY_RATIO_MAX = 11.5


def bill_is_annual(bill: dict[str, Any]) -> bool:
    """True when cadence is yearly. `annual_cents` alone still means monthly-sized reserve."""
    cad = str(bill.get("cadence") or "").strip().lower()
    return cad in ("annual", "yearly", "year")


def bill_interval_months(bill: dict[str, Any]) -> int:
    """Months between dues. Annual cadence is 12. Default is every month.

    `interval_months` 2–6 is an iHerb-style delivery: the full `amount_cents`
    is the cash pull on that cadence (reserve, cash-vs-bills, arrears, clear,
    amount-follow). It is not a 1/N sinking fund. Values outside 1–6 are ignored.
    """
    if bill_is_annual(bill):
        return 12
    raw = bill.get("interval_months")
    if raw is None or raw == "":
        return 1
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return 1
    if 1 <= n <= 6:
        return n
    return 1


def bill_anchor_index(bill: dict[str, Any]) -> int | None:
    """`year * 12 + month - 1` for `anchor` / `anchor_month` (`YYYY-MM`)."""
    raw = bill.get("anchor")
    if raw is None:
        raw = bill.get("anchor_month")
    text = str(raw or "").strip()
    if len(text) < 7 or text[4] != "-":
        return None
    try:
        year = int(text[:4])
        month = int(text[5:7])
    except ValueError:
        return None
    if month < 1 or month > 12:
        return None
    return year * 12 + (month - 1)


def bill_interval_days(bill: dict[str, Any]) -> int | None:
    """Days between dues for fixed-day/week cadences (e.g. 42 for every 6 weeks)."""
    if bill_is_annual(bill):
        return None
    raw = bill.get("interval_days")
    if raw is not None and raw != "":
        try:
            n = int(raw)
        except (TypeError, ValueError):
            return None
        return n if n >= 1 else None
    raw_weeks = bill.get("interval_weeks")
    if raw_weeks is not None and raw_weeks != "":
        try:
            w = int(raw_weeks)
        except (TypeError, ValueError):
            return None
        return w * 7 if w >= 1 else None
    return None


def bill_anchor_date(bill: dict[str, Any]) -> date | None:
    """Parse `anchor_date` (or `YYYY-MM-DD` `anchor`) for day-interval bills."""
    raw = bill.get("anchor_date")
    if raw is None:
        cand = str(bill.get("anchor") or "").strip()
        if len(cand) >= 10:
            raw = cand[:10]
    text = str(raw or "").strip()
    if len(text) < 10:
        return None
    try:
        return parse_ymd(text[:10])
    except ValueError:
        return None


def bill_month_on_cadence(bill: dict[str, Any], year: int, month: int) -> bool:
    """True when this calendar month has a due."""
    if bill_is_annual(bill):
        ann = bill_anniversary_month(bill)
        return ann is not None and month == ann
    interval = bill_interval_months(bill)
    if interval <= 1:
        return True
    anchor = bill_anchor_index(bill)
    if anchor is None:
        return False
    # Anchor is the first due, not only the phase. Earlier months are not arrears.
    idx = year * 12 + (month - 1)
    if idx < anchor:
        return False
    return (idx - anchor) % interval == 0


def reserve_follow_start(
    bill: dict[str, Any],
    as_of: date,
    *,
    lookback_days: int = 62,
    payment_grace_days: int = 40,
) -> date:
    """How far back amount-follow looks. Longer than 62d when dues are N months/days apart."""
    days = max(1, int(lookback_days))
    interval_d = bill_interval_days(bill)
    if interval_d is not None:
        days = max(days, interval_d + max(0, int(payment_grace_days)))
        return as_of - timedelta(days=days)
    interval = bill_interval_months(bill)
    if interval > 1 and not bill_is_annual(bill):
        days = max(days, interval * 31 + max(0, int(payment_grace_days)))
    return as_of - timedelta(days=days)


def bill_auto_annual_enabled(bill: dict[str, Any]) -> bool:
    """Monthly bills that should flip to annual cadence on a ~10× prepay."""
    if bill_is_annual(bill):
        return False
    return bool(bill.get("auto_annual"))


def amount_looks_like_annual_prepay(posted_cents: int, monthly_cents: int) -> bool:
    """True if posted is ~10× the monthly reserve (annual discount, not 12× list)."""
    if posted_cents <= 0 or monthly_cents <= 0:
        return False
    ratio = posted_cents / monthly_cents
    return ANNUAL_PREPAY_RATIO_MIN <= ratio <= ANNUAL_PREPAY_RATIO_MAX


def bill_anniversary_month(bill: dict[str, Any]) -> int | None:
    raw = bill.get("month")
    if raw is None:
        raw = bill.get("anniversary_month")
    if raw is None:
        return None
    try:
        month = int(raw)
    except (TypeError, ValueError):
        return None
    if month < 1 or month > 12:
        return None
    return month


def bill_monthly_reserve_cents(bill: dict[str, Any]) -> int:
    """Monthly amount reserved for a bill.

    Supports:
      - amount_cents: monthly reserve
      - annual_cents: annual total → monthly = round(annual/12)
    annual_cents wins for the monthly figure when both set (amount can mirror it).
    """
    if bill.get("annual_cents") is not None:
        return int(round(int(bill["annual_cents"]) / 12))
    return int(bill.get("amount_cents") or 0)


def bill_cash_pull_cents(bill: dict[str, Any]) -> int:
    """Dollars that actually leave checking on a due.

    Annual cadence → full `annual_cents` (cash-vs-bills). Else the monthly reserve.
    """
    if bill_is_annual(bill) and bill.get("annual_cents") is not None:
        return int(bill["annual_cents"])
    return bill_monthly_reserve_cents(bill)


def saas_tax_pct(bill: dict[str, Any]) -> float | None:
    """~10% CA SaaS tax band, or an explicit per-bill override."""
    pct = bill.get("tax_variance_pct")
    if pct is None and bill.get("saas"):
        pct = DEFAULT_SAAS_TAX_VARIANCE_PCT
    if pct is None:
        return None
    try:
        val = float(pct)
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


def bill_amount_band(
    bill: dict[str, Any],
    *,
    fuzzy_amount_tol_cents: int = 100,
    center_cents: int | None = None,
) -> tuple[int, int]:
    """Return (under_cents, over_cents) vs the monthly reserve (or `center_cents`).

    Default band is ±`fuzzy_amount_tol_cents` ($1). Bills with `saas: true`
    (or an explicit `tax_variance_pct`) also allow ~10% *over* so a
    tax-inclusive SuperGrok charge still clears the pre-tax $30 reserve.
    Under stays at $1 — a $27 US Mobile must not clear a $30 Grok due.
    """
    under = max(0, int(fuzzy_amount_tol_cents))
    over = under
    pct = saas_tax_pct(bill)
    if pct:
        center = (
            int(center_cents)
            if center_cents is not None
            else bill_monthly_reserve_cents(bill)
        )
        extra = int(round(center * pct))
        # Stack $1 slop on the 10% so 10.25% combined-rate rounding still fits.
        over = under + max(0, extra)
    return under, over


def amount_matches_bill(
    posted_cents: int,
    monthly_cents: int,
    under_cents: int,
    over_cents: int,
    *,
    tax_pct: float | None = None,
) -> bool:
    """True if posted is the reserve, the reserve plus tax, or pre-tax of a tax-inclusive reserve.

    Inverse (tax-off) does *not* stack the extra $1 on 10% — that would let
    US Mobile $27 look like pre-tax SuperGrok $30.
    """
    if monthly_cents - under_cents <= posted_cents <= monthly_cents + over_cents:
        return True
    if not tax_pct or posted_cents <= 0 or monthly_cents <= 0:
        return False
    extra = int(round(posted_cents * float(tax_pct)))
    return 0 < monthly_cents - posted_cents <= extra


def bill_due_day(bill: dict[str, Any]) -> int | None:
    """Parse optional day_of_month (1–31); None if unset/invalid."""
    dom = bill.get("day_of_month")
    if dom is None:
        return None
    try:
        due = int(dom)
    except (TypeError, ValueError):
        return None
    if due < 1 or due > 31:
        return None
    return due


def bill_due_date_for_month(bill: dict[str, Any], year: int, month: int) -> date | None:
    """Concrete due date in a given month (clamped to month length).

    Annual cadence only fires in `month` / `anniversary_month`.
    `interval_months` 2–6 only fires on months aligned to `anchor`.
    """
    if not bill_month_on_cadence(bill, year, month):
        return None
    due = bill_due_day(bill)
    if due is None:
        return None
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(due, last))


def bill_renews(bill: dict[str, Any]) -> bool:
    """False only when the row explicitly will not renew. Default is renew."""
    return bill.get("renews") is not False


def _plus_months(d: date, months: int) -> date:
    y, m = _add_months(d.year, d.month, months)
    last = calendar.monthrange(y, m)[1]
    return date(y, m, min(d.day, last))


def bill_nonrenew_end(
    bill: dict[str, Any],
    txns: list[Transaction] | None,
) -> date | None:
    """Day a non-renewing annual would have billed again: last in-band post + 12 months.

    None when the bill renews, or when no in-band post is on the ledger yet.
    Dues on or after this day are not forecast. The 1/12 spread stops at the
    first of that month (charge month through the month before = 12 slices).
    """
    if bill_renews(bill) or not bill_is_annual(bill):
        return None
    last: date | None = None
    for t in txns or []:
        if t.transfer or t.excluded or t.pending:
            continue
        if not _txn_in_annual_band(bill, t):
            continue
        d = parse_ymd(t.date)
        if last is None or d > last:
            last = d
    if last is None:
        return None
    return _plus_months(last, 12)


def bill_due_dates_in_range(
    bill: dict[str, Any],
    range_start: date,
    range_end: date,
    txns: list[Transaction] | None = None,
) -> list[date]:
    """All due dates for bill whose calendar day falls in [range_start, range_end]."""
    if range_start > range_end:
        return []
    active_from = None
    raw_start = bill.get("active_from") or bill.get("start")
    if raw_start:
        try:
            active_from = parse_ymd(str(raw_start))
        except ValueError:
            active_from = None
    coverage_end = bill_nonrenew_end(bill, txns)

    interval_d = bill_interval_days(bill)
    if interval_d is not None:
        anchor_d = bill_anchor_date(bill)
        if anchor_d is None or range_end < anchor_d:
            return []
        start_d = max(range_start, anchor_d)
        if active_from is not None and active_from > start_d:
            start_d = active_from
        if start_d > range_end:
            return []
        offset = (start_d - anchor_d).days
        k0 = (offset + interval_d - 1) // interval_d
        out_d: list[date] = []
        d = anchor_d + timedelta(days=k0 * interval_d)
        while d <= range_end:
            if coverage_end is None or d < coverage_end:
                out_d.append(d)
            d += timedelta(days=interval_d)
        return out_d

    due = bill_due_day(bill)
    if due is None:
        return []
    out: list[date] = []
    y, m = range_start.year, range_start.month
    while True:
        d = bill_due_date_for_month(bill, y, m)
        if (
            d is not None
            and range_start <= d <= range_end
            and (active_from is None or d >= active_from)
            and (coverage_end is None or d < coverage_end)
        ):
            out.append(d)
        if y == range_end.year and m == range_end.month:
            break
        if m == 12:
            y, m = y + 1, 1
        else:
            m += 1
        # safety
        if y > range_end.year + 1:
            break
    return out


def _bill_name_re(bill: dict[str, Any]) -> re.Pattern[str] | None:
    pat = bill.get("match") or bill.get("name") or ""
    if not pat:
        return None
    try:
        return re.compile(pat, re.I)
    except re.error:
        return re.compile(re.escape(str(pat)), re.I)


def _bill_match_blob(t: Transaction) -> str:
    return f"{t.merchant_name or ''} {t.name or ''}"


def _txn_in_annual_band(
    bill: dict[str, Any],
    t: Transaction,
    *,
    fuzzy_amount_tol_cents: int = 100,
) -> bool:
    if not bill_is_annual(bill):
        return False
    cre = _bill_name_re(bill)
    if cre is None or not cre.search(_bill_match_blob(t)):
        return False
    posted = int(t.amount_cents)
    if posted <= 0:
        return False
    pull = bill_cash_pull_cents(bill)
    if pull <= 0:
        return False
    under, over = bill_amount_band(
        bill, fuzzy_amount_tol_cents=fuzzy_amount_tol_cents, center_cents=pull
    )
    return amount_matches_bill(
        posted, pull, under, over, tax_pct=saas_tax_pct(bill)
    )


def annual_in_band_txn_ids(
    bills: list[dict[str, Any]] | None,
    txns: list[Transaction] | None,
    *,
    exclude_pending: bool = True,
    fuzzy_amount_tol_cents: int = 100,
) -> set[str]:
    """Txn ids that are an in-band annual cash pull (so monthly siblings must not claim them)."""
    ids: set[str] = set()
    for b in bills or []:
        if not bill_is_annual(b):
            continue
        for t in txns or []:
            if t.transfer or t.excluded:
                continue
            if exclude_pending and t.pending:
                continue
            if _txn_in_annual_band(
                b, t, fuzzy_amount_tol_cents=fuzzy_amount_tol_cents
            ):
                ids.add(t.id)
    return ids


def annual_bill_posted_in_range(
    bill: dict[str, Any],
    txns: list[Transaction] | None,
    range_start: date,
    range_end: date,
    *,
    exclude_pending: bool = True,
    fuzzy_amount_tol_cents: int = 100,
) -> bool:
    """True if an in-band annual cash pull posted in [range_start, range_end]."""
    if not bill_is_annual(bill) or range_start > range_end:
        return False
    for t in txns or []:
        if t.transfer or t.excluded:
            continue
        if exclude_pending and t.pending:
            continue
        if not _txn_in_annual_band(
            bill, t, fuzzy_amount_tol_cents=fuzzy_amount_tol_cents
        ):
            continue
        d = parse_ymd(t.date)
        if range_start <= d <= range_end:
            return True
    return False


def annual_spend_overage_cents(
    txns: list[Transaction],
    bills: list[dict[str, Any]] | None,
    period_start: date,
    period_end: date,
    exclude_pending: bool = True,
    *,
    fuzzy_amount_tol_cents: int = 100,
) -> int:
    """In-band annual pulls above 1/12 — strip from hardcap spend (timing spread, not a carve-out)."""
    extra = 0
    seen: set[str] = set()
    for b in bills or []:
        if not bill_is_annual(b):
            continue
        monthly = bill_monthly_reserve_cents(b)
        for t in txns:
            if t.id in seen or not counts_as_spend(t, exclude_pending):
                continue
            if not _txn_in_annual_band(
                b, t, fuzzy_amount_tol_cents=fuzzy_amount_tol_cents
            ):
                continue
            d = parse_ymd(t.date)
            if not (period_start <= d <= period_end):
                continue
            seen.add(t.id)
            extra += max(0, int(t.amount_cents) - monthly)
    return extra


def _bill_window(
    bill: dict[str, Any],
    due_d: date,
    *,
    fuzzy_day_slop: int,
    payment_grace_days: int,
) -> tuple[date, date]:
    slop = max(0, int(fuzzy_day_slop))
    grace = max(slop, int(payment_grace_days))
    w0 = due_d - timedelta(days=slop)
    interval_d = bill_interval_days(bill)
    if interval_d is not None:
        next_due: date | None = due_d + timedelta(days=interval_d)
    else:
        # Annual stays on the 40d grace. An every-N-month bill stays open until
        # the next real due, same idea as a monthly bill staying open until next month.
        step = 1 if bill_is_annual(bill) else bill_interval_months(bill)
        ny, nm = _add_months(due_d.year, due_d.month, step)
        next_due = bill_due_date_for_month(bill, ny, nm)
    if next_due is not None:
        w1 = max(due_d + timedelta(days=grace), next_due - timedelta(days=1))
    else:
        w1 = due_d + timedelta(days=grace)
    return w0, w1


def _bill_cycle_start(due_d: date, fuzzy_day_slop: int) -> date:
    """Earliest pay date for this due: the 1st of its month, minus day slop.

    `due - slop` misses a charge early in the due's month (US Mobile on the
    2nd, EFF on the 4th) and an EOM debit on the last day of the prior month.
    """
    slop = max(0, int(fuzzy_day_slop))
    month_open = date(due_d.year, due_d.month, 1) - timedelta(days=slop)
    return min(due_d - timedelta(days=slop), month_open)


def build_bill_payment_credits(
    bill: dict[str, Any],
    txns: list[Transaction],
    *,
    exclude_pending: bool = True,
    fuzzy_amount_tol_cents: int = 100,
    skip_txn_ids: set[str] | None = None,
) -> dict[str, int]:
    """Map txn_id → cents available to clear bill dues (after bounce netting).

    - Name-matching spends become credits (full amount; multi-month 2× autopay OK).
    - Split catch-ups count (e.g. $50 + $112). Only fee-sized crumbs (CSAA ~$20)
      are ignored — not "must be ≥ one full premium".
    - Name-matching refunds/reversals cancel a nearby equal spend (bounce).
    - Annual cadence only accepts in-band cash-pull amounts ($102 not $8.50).
    - Monthly siblings skip `skip_txn_ids` (annual CSAA $115.73 must not clear auto).
    """
    cre = _bill_name_re(bill)
    if cre is None:
        return {}
    monthly = bill_monthly_reserve_cents(bill)
    pull = bill_cash_pull_cents(bill)
    annual = bill_is_annual(bill)
    tol = max(0, int(fuzzy_amount_tol_cents))
    under, over = bill_amount_band(
        bill, fuzzy_amount_tol_cents=tol, center_cents=pull if annual else None
    )
    skip = skip_txn_ids or set()
    spends: list[tuple[date, str, int]] = []
    refunds: list[tuple[date, str, int]] = []
    for t in txns:
        if t.transfer or t.excluded:
            continue
        if t.id in skip and not annual:
            continue
        if not cre.search(_bill_match_blob(t)):
            continue
        d = parse_ymd(t.date)
        if t.amount_cents > 0:
            if exclude_pending and t.pending:
                continue
            spends.append((d, t.id, int(t.amount_cents)))
        elif t.amount_cents < 0:
            refunds.append((d, t.id, abs(int(t.amount_cents))))

    dead: set[str] = set()
    for rd, _rid, ramt in sorted(refunds, key=lambda x: x[0]):
        best = None
        best_gap = 10**9
        for sd, sid, samt in spends:
            if sid in dead:
                continue
            if abs(samt - ramt) > tol:
                continue
            gap = abs((sd - rd).days)
            if gap <= 21 and gap < best_gap:
                best_gap = gap
                best = sid
        if best is not None:
            dead.add(best)

    credits: dict[str, int] = {}
    # Drop add-on/NSF-sized crumbs only. Floor is just over half a premium,
    # capped at $30, so a $50 partial on a ~$69 bill still counts and a $20
    # CSAA fee does not. (Old rule required ≥ full premium and ate catch-ups.)
    if monthly > 0:
        min_credit = min(monthly // 2 + 1, 3000)
    else:
        min_credit = 1
    tax_pct = saas_tax_pct(bill)
    for _d, sid, samt in spends:
        if sid in dead:
            continue
        if annual:
            if not amount_matches_bill(samt, pull, under, over, tax_pct=tax_pct):
                continue
        elif samt < min_credit:
            continue
        credits[sid] = samt
    return credits


def bill_occurrence_cleared(
    bill: dict[str, Any],
    due_d: date,
    txns: list[Transaction],
    *,
    claimed_ids: set[str],
    exclude_pending: bool = True,
    fuzzy: bool = True,
    fuzzy_amount_tol_cents: int = 100,
    fuzzy_day_slop: int = 2,
    payment_grace_days: int = 40,
    payment_credits: dict[str, int] | None = None,
) -> bool:
    """True if credits cover one monthly due; allocates from pool (supports 2× pays).

    Pay dates run from the 1st of the due's month (minus slop) through the grace
    cap. Named charges and opaque MasterMoney rows with a full in-band amount
    share one date-ordered pool, so an earlier unnamed debit pays this due
    before a later named charge in the grace tail.
    Leftover on a credit already applied to an earlier due rolls forward so a
    late-July catch-up can prepay August. Bounces netted in payment_credits;
    fee-sized name-matching crumbs stay ignored.
    Annual dues need the cash pull (e.g. $102), not the 1/12 reserve.
    """
    monthly = bill_monthly_reserve_cents(bill)
    pull = bill_cash_pull_cents(bill)
    if monthly <= 0 or pull <= 0:
        return False
    tol = max(0, int(fuzzy_amount_tol_cents))
    under, over = bill_amount_band(
        bill, fuzzy_amount_tol_cents=tol, center_cents=pull
    )
    _tight, w1 = _bill_window(
        bill, due_d, fuzzy_day_slop=fuzzy_day_slop, payment_grace_days=payment_grace_days
    )
    w0 = min(_tight, _bill_cycle_start(due_d, fuzzy_day_slop))

    credits = payment_credits
    if credits is None:
        credits = build_bill_payment_credits(
            bill,
            txns,
            exclude_pending=exclude_pending,
            fuzzy_amount_tol_cents=tol,
        )
    # Opaque full-amount MasterMoney joins the pool. Fuzzy below stays on the
    # tight window so a random same-dollar purchase mid-month cannot clear.
    cre = _bill_name_re(bill)
    tax = saas_tax_pct(bill)
    for t in txns:
        if credits.get(t.id, 0) > 0 or t.id in claimed_ids:
            continue
        if not counts_as_spend(t, exclude_pending):
            continue
        posted = int(t.amount_cents)
        if posted <= 0:
            continue
        if cre is not None and cre.search(_bill_match_blob(t)):
            continue
        if not is_opaque_mastermoney(name=t.name or "", merchant_name=t.merchant_name):
            continue
        d = parse_ymd(t.date)
        if not (_bill_cycle_start(due_d, fuzzy_day_slop) <= d <= w1):
            continue
        if not amount_matches_bill(posted, pull, under, over, tax_pct=tax):
            continue
        credits[t.id] = posted

    dated: list[tuple[date, str]] = []
    for t in txns:
        have = credits.get(t.id, 0)
        if have <= 0:
            continue
        d = parse_ymd(t.date)
        if w0 <= d <= w1 or t.id in claimed_ids:
            dated.append((d, t.id))
    dated.sort(key=lambda x: x[0])
    need = pull
    used_dates: list[date] = []
    cleared = False
    for _d, tid in dated:
        have = credits.get(tid, 0)
        if have <= 0:
            continue
        take = min(have, need)
        credits[tid] = have - take
        need -= take
        claimed_ids.add(tid)
        used_dates.append(_d)
        if need <= under:
            cleared = True
            break
    # Split catch-up: unused sibling in this window within a few days of a
    # used credit (Jul 27 $50 + Jul 29 $112) can prepay the next due.
    # Do not roll a week-apart extra (Feb 12 endorsement) across the year.
    if used_dates:
        for t in txns:
            if credits.get(t.id, 0) <= 0 or t.id in claimed_ids:
                continue
            d = parse_ymd(t.date)
            if not (w0 <= d <= w1):
                continue
            if any(abs((d - ud).days) <= 4 for ud in used_dates):
                claimed_ids.add(t.id)
    if cleared:
        return True

    if not fuzzy:
        return False

    # Fuzzy $ ≈ 1× monthly only for opaque descriptors (no bill-name match).
    # Name-matching spends/refunds are handled solely via payment_credits so a
    # bounced CSAA charge cannot fuzzy-clear a due after netting.
    cre = _bill_name_re(bill)
    for t in txns:
        if t.id in claimed_ids:
            continue
        if cre is not None and cre.search(_bill_match_blob(t)):
            continue
        if not counts_as_spend(t, exclude_pending):
            continue
        if int(t.amount_cents) <= 0:
            continue
        d = parse_ymd(t.date)
        # Tight window only. Early-month MasterMoney is in the pool above;
        # a same-dollar purchase on the 15th must not fuzzy-clear an EOM due.
        if not (_tight <= d <= w1):
            continue
        if amount_matches_bill(
            int(t.amount_cents),
            pull,
            under,
            over,
            tax_pct=saas_tax_pct(bill),
        ):
            claimed_ids.add(t.id)
            return True
    return False



def bill_posted_in_period(
    bill: dict[str, Any],
    txns: list[Transaction],
    period_start: date,
    period_end: date,
    exclude_pending: bool = True,
    *,
    claimed_ids: set[str] | None = None,
    fuzzy: bool = True,
    fuzzy_amount_tol_cents: int = 100,
    fuzzy_day_slop: int = 2,
    as_of: date | None = None,
    payment_grace_days: int = 21,
) -> bool:
    """True if any occurrence in [period_start, period_end] is cleared (compat helper)."""
    claimed = claimed_ids if claimed_ids is not None else set()
    dues = bill_due_dates_in_range(bill, period_start, period_end)
    if not dues:
        if bill_interval_days(bill) is not None:
            return False
        # fall back: single window match (unscheduled / no DOM)
        cre = _bill_name_re(bill)
        if cre is None:
            return False
        for t in txns:
            if t.id in claimed or not counts_as_spend(t, exclude_pending):
                continue
            d = parse_ymd(t.date)
            if not (period_start <= d <= period_end):
                continue
            blob = f"{t.merchant_name or ''} {t.name or ''}"
            if cre.search(blob):
                claimed.add(t.id)
                return True
        return False
    for due_d in dues:
        if bill_occurrence_cleared(
            bill,
            due_d,
            txns,
            claimed_ids=claimed,
            exclude_pending=exclude_pending,
            fuzzy=fuzzy,
            fuzzy_amount_tol_cents=fuzzy_amount_tol_cents,
            fuzzy_day_slop=fuzzy_day_slop,
            payment_grace_days=payment_grace_days,
        ):
            return True
    return False


def _saas_post_for_due(
    bill: dict[str, Any],
    due_d: date,
    txns: list[Transaction],
    *,
    exclude_pending: bool = True,
    fuzzy_amount_tol_cents: int = 100,
    fuzzy_day_slop: int = 2,
    payment_grace_days: int = 40,
) -> tuple[Transaction, int] | None:
    """Single in-band charge in this due's window (name or opaque)."""
    monthly = bill_monthly_reserve_cents(bill)
    if monthly <= 0:
        return None
    under, over = bill_amount_band(bill, fuzzy_amount_tol_cents=fuzzy_amount_tol_cents)
    pct = saas_tax_pct(bill)
    w0, w1 = _bill_window(
        bill, due_d, fuzzy_day_slop=fuzzy_day_slop, payment_grace_days=payment_grace_days
    )
    hits: list[Transaction] = []
    for t in txns:
        if not counts_as_spend(t, exclude_pending):
            continue
        posted = int(t.amount_cents)
        if posted <= 0:
            continue
        d = parse_ymd(t.date)
        if not (w0 <= d <= w1):
            continue
        if not amount_matches_bill(posted, monthly, under, over, tax_pct=pct):
            continue
        hits.append(t)
    if not hits:
        return None
    hits.sort(key=lambda t: (abs((parse_ymd(t.date) - due_d).days), t.date, t.id))
    t = hits[0]
    return t, int(t.amount_cents)


def proposed_saas_reserve_updates(
    bills: list[dict[str, Any]] | None,
    txns: list[Transaction] | None,
    *,
    as_of: date,
    exclude_pending: bool = True,
    fuzzy_amount_tol_cents: int = 100,
    fuzzy_day_slop: int = 2,
    payment_grace_days: int = 40,
    lookback_days: int = 62,
) -> list[dict[str, Any]]:
    """SaaS bills whose latest in-band post differs from the configured reserve.

    SuperGrok posts as opaque MasterMoney, so opaque fuzzy hits count — but only
    amounts in the ~10% tax band of the current reserve ($15 usage will not).
    """
    out: list[dict[str, Any]] = []
    tol = max(0, int(fuzzy_amount_tol_cents))
    for bill in bills or []:
        if bill.get("cash_only"):
            continue
        if saas_tax_pct(bill) is None:
            continue
        if bill_is_annual(bill) or bill.get("annual_cents") is not None:
            continue
        monthly = bill_monthly_reserve_cents(bill)
        if monthly <= 0:
            continue
        start = reserve_follow_start(
            bill,
            as_of,
            lookback_days=lookback_days,
            payment_grace_days=payment_grace_days,
        )
        dues = sorted(
            bill_due_dates_in_range(bill, start, as_of),
            reverse=True,
        )
        for due_d in dues:
            hit = _saas_post_for_due(
                bill,
                due_d,
                txns or [],
                exclude_pending=exclude_pending,
                fuzzy_amount_tol_cents=tol,
                fuzzy_day_slop=fuzzy_day_slop,
                payment_grace_days=payment_grace_days,
            )
            if hit is None:
                continue
            t, posted = hit
            if abs(posted - monthly) <= tol:
                break
            out.append(
                {
                    "name": bill.get("name") or "",
                    "old_cents": monthly,
                    "new_cents": posted,
                    "txn_id": t.id,
                    "date": t.date[:10],
                }
            )
            break
    return out


def apply_saas_reserve_updates_to_bills(
    bills: list[dict[str, Any]] | None,
    updates: list[dict[str, Any]] | None,
) -> int:
    """Set amount_cents (or annual_cents for annual bills) on matching bill names."""
    if not bills or not updates:
        return 0
    by_name = {str(u.get("name") or ""): int(u["new_cents"]) for u in updates if u.get("name")}
    n = 0
    for bill in bills:
        name = str(bill.get("name") or "")
        if name not in by_name:
            continue
        new = by_name[name]
        if bill_is_annual(bill) and bill.get("annual_cents") is not None:
            if int(bill.get("annual_cents") or 0) == new:
                continue
            bill["annual_cents"] = new
            if "amount_cents" in bill:
                bill["amount_cents"] = int(round(new / 12))
            n += 1
            continue
        if int(bill.get("amount_cents") or 0) == new:
            continue
        bill["amount_cents"] = new
        n += 1
    return n


def _txn_matches_bill_name(bill: dict[str, Any], t: Transaction) -> bool:
    cre = _bill_name_re(bill)
    return bool(cre and cre.search(_bill_match_blob(t)))


def _txn_matches_any_bill_name(
    t: Transaction, bills: list[dict[str, Any]] | None
) -> bool:
    return any(_txn_matches_bill_name(b, t) for b in bills or [])


# Named subscription price follow. $10 covers a small bill's real hike
# (EFF $26 → $31 is 19%, outside 10%). 10% still covers a large bill's
# ordinary drift (CSAA). Whichever is larger. Opaque matching stays on
# the SaaS tax band so this wider band cannot pair EFF with US Mobile.
SUBSCRIPTION_FOLLOW_FLOOR_CENTS = 1000
SUBSCRIPTION_FOLLOW_PCT = 0.10


def subscription_amount_slack_cents(monthly_cents: int) -> int:
    """Same-subscription band: the larger of $10 or 10%.

    Named posts only. Opaque matching stays on the SaaS tax band so a
    $25.75 EFF charge cannot clear a $27 US Mobile due.
    """
    monthly = max(0, int(monthly_cents))
    return max(
        SUBSCRIPTION_FOLLOW_FLOOR_CENTS,
        int(round(monthly * SUBSCRIPTION_FOLLOW_PCT)),
    )


def subscription_amount_similar(posted_cents: int, monthly_cents: int) -> bool:
    if posted_cents <= 0 or monthly_cents <= 0:
        return False
    slack = subscription_amount_slack_cents(monthly_cents)
    return abs(int(posted_cents) - int(monthly_cents)) <= slack


def subscription_amount_jumped(posted_cents: int, monthly_cents: int) -> bool:
    """True when a named post is above the same-subscription band."""
    if posted_cents <= 0 or monthly_cents <= 0:
        return False
    slack = subscription_amount_slack_cents(monthly_cents)
    return int(posted_cents) > int(monthly_cents) + slack


def _post_is_sibling_bill(
    bill: dict[str, Any],
    txn: Transaction,
    bills: list[dict[str, Any]] | None,
) -> bool:
    """True when this charge is another bill's cash pull (USM $75 insurance)."""
    posted = int(txn.amount_cents)
    name = str(bill.get("name") or "")
    for other in bills or []:
        if other is bill or str(other.get("name") or "") == name:
            continue
        if not _txn_matches_bill_name(other, txn):
            continue
        pull = bill_cash_pull_cents(other)
        if pull > 0 and abs(posted - pull) <= 100:
            return True
    return False


def _named_subscription_posts(
    bill: dict[str, Any],
    due_d: date,
    txns: list[Transaction],
    bills: list[dict[str, Any]] | None,
    *,
    exclude_pending: bool = True,
    fuzzy_day_slop: int = 2,
    payment_grace_days: int = 40,
) -> list[Transaction]:
    """Named spends in this due's window that could be the subscription price.

    Drops fee-sized crumbs, ~10× annual prepays, and a sibling bill's lump.
    For annual bills, compares against `annual_cents` and requires at least
    half the annual amount so smaller same-merchant purchases are ignored.
    """
    is_annual = bill_is_annual(bill) and bill.get("annual_cents") is not None
    expected = bill_cash_pull_cents(bill) if is_annual else bill_monthly_reserve_cents(bill)
    if expected <= 0:
        return []
    min_credit = expected // 2 + 1 if is_annual else min(expected // 2 + 1, 3000)
    w0, w1 = _bill_window(
        bill,
        due_d,
        fuzzy_day_slop=fuzzy_day_slop,
        payment_grace_days=payment_grace_days,
    )
    hits: list[Transaction] = []
    for txn in txns:
        if not counts_as_spend(txn, exclude_pending):
            continue
        posted = int(txn.amount_cents)
        if posted < min_credit:
            continue
        if not (w0 <= parse_ymd(txn.date) <= w1):
            continue
        if not _txn_matches_bill_name(bill, txn):
            continue
        if not is_annual and amount_looks_like_annual_prepay(posted, expected):
            continue
        if _post_is_sibling_bill(bill, txn, bills):
            continue
        hits.append(txn)
    return hits


def proposed_subscription_reserve_updates(
    bills: list[dict[str, Any]] | None,
    txns: list[Transaction] | None,
    *,
    as_of: date,
    exclude_pending: bool = True,
    fuzzy_amount_tol_cents: int = 100,
    fuzzy_day_slop: int = 2,
    payment_grace_days: int = 40,
    lookback_days: int = 62,
) -> dict[str, list[dict[str, Any]]]:
    """Named due-window posts follow the reserve when the price is similar.

    Within the larger of $10 or 10%: rewrite `amount_cents` when the post is
    more than $1 off the reserve. Above that band on the way up: do not
    rewrite; return an ask. A split catch-up (two posts) is neither a new
    price nor an ask.
    Newest due with a named post wins, so an older lump cannot move today's reserve.
    """
    updates: list[dict[str, Any]] = []
    asks: list[dict[str, Any]] = []
    tol = max(0, int(fuzzy_amount_tol_cents))
    bill_list = list(bills or [])
    rows = txns or []
    for bill in bill_list:
        if bill.get("cash_only"):
            continue
        if bill.get("follow_amount") is False:
            continue
        is_annual = bill_is_annual(bill) and bill.get("annual_cents") is not None
        if is_annual:
            if not bill_renews(bill):
                continue
            expected = bill_cash_pull_cents(bill)
        else:
            if bill_is_annual(bill) or bill.get("annual_cents") is not None:
                continue
            expected = bill_monthly_reserve_cents(bill)
        if expected <= 0:
            continue
        start = reserve_follow_start(
            bill,
            as_of,
            lookback_days=lookback_days,
            payment_grace_days=payment_grace_days,
        )
        dues = sorted(bill_due_dates_in_range(bill, start, as_of), reverse=True)
        for due_d in dues:
            posts = _named_subscription_posts(
                bill,
                due_d,
                rows,
                bill_list,
                exclude_pending=exclude_pending,
                fuzzy_day_slop=fuzzy_day_slop,
                payment_grace_days=payment_grace_days,
            )
            if not posts:
                continue
            similar = [
                txn
                for txn in posts
                if subscription_amount_similar(int(txn.amount_cents), expected)
            ]
            if similar:
                similar.sort(
                    key=lambda txn: (
                        abs((parse_ymd(txn.date) - due_d).days),
                        txn.date,
                        txn.id,
                    )
                )
                txn = similar[0]
                posted = int(txn.amount_cents)
                if abs(posted - expected) > tol:
                    updates.append(
                        {
                            "name": bill.get("name") or "",
                            "old_cents": expected,
                            "new_cents": posted,
                            "txn_id": txn.id,
                            "date": txn.date[:10],
                        }
                    )
                break
            if len(posts) == 1 and subscription_amount_jumped(
                int(posts[0].amount_cents), expected
            ):
                txn = posts[0]
                asks.append(
                    {
                        "name": bill.get("name") or "",
                        "old_cents": expected,
                        "posted_cents": int(txn.amount_cents),
                        "txn_id": txn.id,
                        "date": txn.date[:10],
                    }
                )
            break
    return {"updates": updates, "asks": asks}


def proposed_auto_annual_conversions(
    bills: list[dict[str, Any]] | None,
    txns: list[Transaction] | None,
    *,
    as_of: date,
    exclude_pending: bool = True,
    fuzzy_day_slop: int = 2,
    payment_grace_days: int = 40,
    lookback_days: int = 62,
) -> list[dict[str, Any]]:
    """Monthly `auto_annual` bills whose latest ~10× prepay should become annual cadence.

    Named 10× always wins. Opaque MasterMoney only if it matches no bill name, sits
    in a due window, and is closer in ratio/due than a sibling auto_annual bill.
    """
    out: list[dict[str, Any]] = []
    claimed: set[str] = set()
    converted: set[str] = set()
    start = as_of - timedelta(days=max(1, int(lookback_days)))
    txns = txns or []
    candidates = [b for b in bills or [] if bill_auto_annual_enabled(b)]

    def _row(bill: dict[str, Any], t: Transaction, monthly: int) -> dict[str, Any]:
        return {
            "name": bill.get("name") or "",
            "old_cents": monthly,
            "new_cents": int(t.amount_cents),
            "txn_id": t.id,
            "date": t.date[:10],
        }

    for bill in candidates:
        monthly = bill_monthly_reserve_cents(bill)
        if monthly <= 0:
            continue
        hits: list[Transaction] = []
        for t in txns:
            if not counts_as_spend(t, exclude_pending):
                continue
            if int(t.amount_cents) <= 0:
                continue
            d = parse_ymd(t.date)
            if not (start <= d <= as_of):
                continue
            if not _txn_matches_bill_name(bill, t):
                continue
            if not amount_looks_like_annual_prepay(int(t.amount_cents), monthly):
                continue
            hits.append(t)
        if not hits:
            continue
        hits.sort(key=lambda t: (t.date, t.id), reverse=True)
        t = hits[0]
        out.append(_row(bill, t, monthly))
        claimed.add(t.id)
        converted.add(str(bill.get("name") or ""))

    opaque_opts: list[tuple[tuple[Any, ...], dict[str, Any], Transaction, int]] = []
    for bill in candidates:
        name = str(bill.get("name") or "")
        if name in converted:
            continue
        monthly = bill_monthly_reserve_cents(bill)
        if monthly <= 0:
            continue
        for due_d in bill_due_dates_in_range(bill, start, as_of):
            w0, w1 = _bill_window(
                bill,
                due_d,
                fuzzy_day_slop=fuzzy_day_slop,
                payment_grace_days=payment_grace_days,
            )
            for t in txns:
                if t.id in claimed:
                    continue
                if not counts_as_spend(t, exclude_pending):
                    continue
                posted = int(t.amount_cents)
                if posted <= 0:
                    continue
                if not is_opaque_mastermoney(name=t.name or "", merchant_name=t.merchant_name):
                    continue
                if _txn_matches_any_bill_name(t, bills):
                    continue
                d = parse_ymd(t.date)
                if not (w0 <= d <= w1 and d <= as_of):
                    continue
                if not amount_looks_like_annual_prepay(posted, monthly):
                    continue
                ratio = posted / monthly
                score = (
                    abs(ratio - 10.0),
                    abs((d - due_d).days),
                    t.date,
                    t.id,
                )
                opaque_opts.append((score, bill, t, monthly))
    opaque_opts.sort(key=lambda x: x[0])
    for _score, bill, t, monthly in opaque_opts:
        name = str(bill.get("name") or "")
        if name in converted or t.id in claimed:
            continue
        out.append(_row(bill, t, monthly))
        claimed.add(t.id)
        converted.add(name)
    return out


def apply_auto_annual_conversions_to_bills(
    bills: list[dict[str, Any]] | None,
    updates: list[dict[str, Any]] | None,
) -> int:
    """Flip matching bills to annual cadence. Returns how many bills changed."""
    if not bills or not updates:
        return 0
    by_name = {str(u.get("name") or ""): u for u in updates if u.get("name")}
    n = 0
    for bill in bills:
        name = str(bill.get("name") or "")
        u = by_name.get(name)
        if not u:
            continue
        posted = int(u["new_cents"])
        d = parse_ymd(str(u.get("date") or ""))
        if bill_is_annual(bill) and int(bill.get("annual_cents") or 0) == posted:
            continue
        bill["cadence"] = "annual"
        bill["annual_cents"] = posted
        bill["month"] = d.month
        bill["day_of_month"] = d.day
        bill["amount_cents"] = int(round(posted / 12))
        n += 1
    return n


def bill_due_phase(bill: dict[str, Any], as_of: date, *, posted: bool) -> str:
    """Coaching label: posted | overdue | due_today | upcoming | unscheduled."""
    if posted:
        return "posted"
    due = bill_due_day(bill)
    if due is None:
        return "unscheduled"
    if as_of.day < due:
        return "upcoming"
    if as_of.day == due:
        return "due_today"
    return "overdue"


def bill_is_remaining(
    bill: dict[str, Any],
    as_of: date,
    *,
    posted: bool,
    period_kind: str = "calendar",
    period_start: date | None = None,
    period_end: date | None = None,
    horizon_days: int = 7,
) -> bool:
    """Whether a *single* unposted occurrence should count (legacy/single-shot).

    Prefer effective_bills_reserve_cents (per-occurrence arrears). Kept for tests/callers.
    """
    if posted:
        return False
    kind = (period_kind or "calendar").strip().lower()
    due_dom = bill_due_day(bill)
    interval_d = bill_interval_days(bill)

    if kind in ("rolling", "rolling_30d", "rolling30", "r30"):
        rs = period_start or as_of
        re_ = period_end or as_of
        if interval_d is not None:
            return bool(bill_due_dates_in_range(bill, rs, re_))
        if due_dom is None:
            return True
        dues = bill_due_dates_in_range(bill, rs, re_)
        if dues:
            return True
        d_this = bill_due_date_for_month(bill, as_of.year, as_of.month)
        if d_this is not None and d_this < as_of and rs <= d_this:
            return True
        return False

    if interval_d is not None:
        return bool(bill_due_dates_in_range(bill, date(as_of.year, as_of.month, 1), month_end(as_of)))
    if due_dom is None:
        return True
    due_d = bill_due_date_for_month(bill, as_of.year, as_of.month)
    if due_d is None:
        return True
    if due_d <= as_of:
        return True
    # Calendar upcoming = rest of this month (horizon_days ignored).
    return due_d <= month_end(as_of)


def _add_months(y: int, m: int, delta: int) -> tuple[int, int]:
    idx = y * 12 + (m - 1) + delta
    return idx // 12, idx % 12 + 1


def bill_reserve_range(
    as_of: date,
    *,
    period_kind: str,
    period_start: date | None,
    period_end: date | None,
    horizon_days: int,
    arrears_lookback_months: int,
) -> tuple[date, date]:
    """Inclusive due-date range to consider for reserves (past arrears + upcoming)."""
    lookback = max(0, int(arrears_lookback_months))
    y, m = _add_months(as_of.year, as_of.month, -lookback)
    range_start = date(y, m, 1)
    kind = (period_kind or "calendar").strip().lower()
    if kind in ("rolling", "rolling_30d", "rolling30", "r30"):
        range_end = period_end or as_of
        if period_start is not None and period_start < range_start:
            # still allow arrears before window start
            pass
        return range_start, range_end
    # calendar: rest of as_of's month (do not leak into next month via as_of+N)
    _ = horizon_days
    range_end = period_end or month_end(as_of)
    return range_start, range_end


def effective_bills_reserve_cents(
    bills: list[dict[str, Any]] | None,
    txns: list[Transaction] | None,
    period_start: date | None = None,
    period_end: date | None = None,
    exclude_pending: bool = True,
    as_of: date | None = None,
    *,
    period_kind: str = "calendar",
    horizon_days: int = 7,
    fuzzy: bool = True,
    fuzzy_amount_tol_cents: int = 100,
    fuzzy_day_slop: int = 2,
    window_end: date | None = None,
    arrears_lookback_months: int = 6,
    payment_grace_days: int = 40,
) -> int:
    """Sum reserves with **arrears stacking** (unpaid past dues accumulate).

    For each monthly bill occurrence:
      - Past/today unpaid (within lookback) → +monthly each
      - Future: calendar if due later this month; rolling if due in window
    Annual cadence: always +1/12 (sinking fund), once — never 12 stacked dues.
    Clears that month's 1/12 when an in-band cash pull posts in as_of's calendar month
    (the lump's extra is stripped from spend instead).
    Clearing is per-occurrence (exact name or fuzzy $), FIFO oldest-first via claim set.
    """
    reserved = 0
    claimed: set[str] = set()
    ref = as_of or period_end or period_start
    if ref is None:
        # No date context (legacy callers): one monthly each, no stacking
        return sum(
            bill_monthly_reserve_cents(b)
            for b in (bills or [])
            if not b.get("cash_only") and bill_monthly_reserve_cents(b) > 0
        )
    remain_end = window_end or period_end
    kind = (period_kind or "calendar").strip().lower()
    is_rolling = kind in ("rolling", "rolling_30d", "rolling30", "r30")
    range_start, range_end = bill_reserve_range(
        ref,
        period_kind=kind,
        period_start=period_start,
        period_end=remain_end,
        horizon_days=horizon_days,
        arrears_lookback_months=arrears_lookback_months,
    )
    txns = txns or []
    annual_ids = annual_in_band_txn_ids(
        bills,
        txns,
        exclude_pending=exclude_pending,
        fuzzy_amount_tol_cents=fuzzy_amount_tol_cents,
    )

    for b in bills or []:
        if b.get("cash_only"):
            continue
        monthly = bill_monthly_reserve_cents(b)
        if monthly <= 0:
            continue

        if bill_is_annual(b):
            raw_start = b.get("active_from") or b.get("start")
            if raw_start:
                try:
                    if ref < parse_ymd(str(raw_start)):
                        continue
                except ValueError:
                    pass
            coverage_end = bill_nonrenew_end(b, txns)
            # Paid term is fully spread once the renewal month starts.
            if coverage_end is not None and ref >= date(coverage_end.year, coverage_end.month, 1):
                continue
            month_start = date(ref.year, ref.month, 1)
            if annual_bill_posted_in_range(
                b,
                txns,
                month_start,
                month_end(ref),
                exclude_pending=exclude_pending,
                fuzzy_amount_tol_cents=fuzzy_amount_tol_cents,
            ):
                continue
            reserved += monthly
            continue

        pay_credits = build_bill_payment_credits(
            b,
            txns,
            exclude_pending=exclude_pending,
            fuzzy_amount_tol_cents=fuzzy_amount_tol_cents,
            skip_txn_ids=annual_ids,
        )

        dues = bill_due_dates_in_range(b, range_start, range_end)
        if not dues and bill_due_day(b) is None and bill_interval_days(b) is None:
            # Unscheduled: at most one reserve if not cleared in current spend window
            posted = False
            if period_start is not None and period_end is not None:
                posted = bill_posted_in_period(
                    b,
                    txns,
                    period_start,
                    period_end,
                    exclude_pending,
                    claimed_ids=claimed,
                    fuzzy=fuzzy,
                    fuzzy_amount_tol_cents=fuzzy_amount_tol_cents,
                    fuzzy_day_slop=fuzzy_day_slop,
                    as_of=ref,
                    payment_grace_days=payment_grace_days,
                )
            if not posted:
                reserved += monthly
            continue

        # Oldest first so payments clear arrears before current
        for due_d in sorted(dues):
            if due_d > ref:
                # upcoming
                if is_rolling:
                    rs = period_start or ref
                    re_ = remain_end or ref
                    if not (rs <= due_d <= re_):
                        continue
                else:
                    cap = remain_end or month_end(ref)
                    if due_d > cap:
                        continue
            # past/today always candidates when in range_start..range_end
            if bill_occurrence_cleared(
                b,
                due_d,
                txns,
                claimed_ids=claimed,
                exclude_pending=exclude_pending,
                fuzzy=fuzzy,
                fuzzy_amount_tol_cents=fuzzy_amount_tol_cents,
                fuzzy_day_slop=fuzzy_day_slop,
                payment_grace_days=payment_grace_days,
                payment_credits=pay_credits,
            ):
                continue
            reserved += monthly
    return reserved


def upcoming_unpaid_bills_cents(
    bills: list[dict[str, Any]] | None,
    txns: list[Transaction] | None,
    as_of: date,
    *,
    horizon_days: int = 7,
    exclude_pending: bool = True,
    fuzzy: bool = True,
    fuzzy_amount_tol_cents: int = 100,
    fuzzy_day_slop: int = 2,
    payment_grace_days: int = 40,
    include_arrears: bool = False,
) -> int:
    """Unpaid bill dues in [as_of, as_of+horizon_days].

    Default skips arrears outside that window (STS-style lead). Cash-vs-bills
    passes include_arrears=True: still start at horizon, then stay until the
    named post clears, capped at payment_grace_days after due.
    Annual cadence adds the cash pull (e.g. $102), not 1/12.
    """
    end = as_of + timedelta(days=max(0, int(horizon_days)))
    grace = max(0, int(payment_grace_days))
    claimed: set[str] = set()
    total = 0
    txns = txns or []
    annual_ids = annual_in_band_txn_ids(
        bills,
        txns,
        exclude_pending=exclude_pending,
        fuzzy_amount_tol_cents=fuzzy_amount_tol_cents,
    )
    shared_cash_only_credits: dict[str, dict[str, int]] = {}
    for b in bills or []:
        pull = bill_cash_pull_cents(b)
        if pull <= 0:
            continue
        is_cash_only = bool(b.get("cash_only"))
        match_key = str(b.get("match") or "").strip().lower()
        if is_cash_only and match_key:
            if match_key not in shared_cash_only_credits:
                pool_bill = {**b, "amount_cents": 1, "cadence": "monthly"}
                shared_cash_only_credits[match_key] = build_bill_payment_credits(
                    pool_bill,
                    txns,
                    exclude_pending=exclude_pending,
                    fuzzy_amount_tol_cents=fuzzy_amount_tol_cents,
                    skip_txn_ids=annual_ids,
                )
            pay_credits = shared_cash_only_credits[match_key]
        else:
            pay_credits = build_bill_payment_credits(
                b,
                txns,
                exclude_pending=exclude_pending,
                fuzzy_amount_tol_cents=fuzzy_amount_tol_cents,
                skip_txn_ids=annual_ids,
            )
        dues: list[date] = []
        if include_arrears and grace > 0:
            arrears_end = as_of - timedelta(days=1)
            arrears_start = as_of - timedelta(days=grace)
            if arrears_start <= arrears_end:
                dues.extend(bill_due_dates_in_range(b, arrears_start, arrears_end, txns))
        dues.extend(bill_due_dates_in_range(b, as_of, end, txns))
        seen: set[date] = set()
        for due_d in dues:
            if due_d in seen:
                continue
            seen.add(due_d)
            if bill_occurrence_cleared(
                b,
                due_d,
                txns,
                claimed_ids=claimed,
                exclude_pending=exclude_pending,
                fuzzy=fuzzy,
                fuzzy_amount_tol_cents=fuzzy_amount_tol_cents,
                fuzzy_day_slop=fuzzy_day_slop,
                payment_grace_days=payment_grace_days,
                payment_credits=pay_credits,
            ):
                continue
            total += pull
    return total


# 3d 200% both (2026-09-20): narrower window than 5d, extra headroom vs bounce.
CASH_BILLS_HORIZON_DAYS = 3
CASH_BILLS_COVER_MULT = 2.0


def canned_cash_bills_cents(
    bills: list[dict[str, Any]] | None,
    txns: list[Transaction] | None,
    as_of: date,
    *,
    hardcap_cents: int,
    days_in_period: int,
    cash_cents: int | None,
    exclude_pending: bool = True,
    fuzzy: bool = True,
    fuzzy_amount_tol_cents: int = 100,
    fuzzy_day_slop: int = 2,
    payment_grace_days: int = 40,
) -> int:
    """Unpaid material dues in the canned horizon, else 0 (hide the cash line).

    Material = cash pull ≥ half a daily allotment (hardcap / days_in / 2).
    Annual bills use the lump (e.g. $102), not 1/12 — else they hide under the floor.
    Starts 3d before due; stays until the named post clears (grace cap).
    Hide when cash is None, nothing due, or cash ≥ COVER_MULT × those dues.
    """
    if cash_cents is None:
        return 0
    days = max(int(days_in_period or 30), 1)
    cap = max(int(hardcap_cents or 0), 0)
    floor = int(round((cap / days) / 2.0))
    material = [
        b
        for b in (bills or [])
        if bill_cash_pull_cents(b) >= floor
    ]
    due = upcoming_unpaid_bills_cents(
        material,
        txns,
        as_of,
        horizon_days=CASH_BILLS_HORIZON_DAYS,
        exclude_pending=exclude_pending,
        fuzzy=fuzzy,
        fuzzy_amount_tol_cents=fuzzy_amount_tol_cents,
        fuzzy_day_slop=fuzzy_day_slop,
        payment_grace_days=payment_grace_days,
        include_arrears=True,
    )
    if due <= 0:
        return 0
    if cash_cents >= int(round(CASH_BILLS_COVER_MULT * due)):
        return 0
    return due


def bill_cash_pile(bill: dict[str, Any] | None) -> str:
    """Which CU checking the bill ACH/card hits. Default NorCal (current autopay)."""
    raw = str((bill or {}).get("institution") or "norcal").lower()
    if "alliant" in raw:
        return "alliant"
    return "norcal"


def canned_cash_bills_by_cu(
    bills: list[dict[str, Any]] | None,
    txns: list[Transaction] | None,
    as_of: date,
    *,
    hardcap_cents: int,
    days_in_period: int,
    cash_by_cu: dict[str, int],
    exclude_pending: bool = True,
    fuzzy: bool = True,
    fuzzy_amount_tol_cents: int = 100,
    fuzzy_day_slop: int = 2,
    payment_grace_days: int = 40,
) -> list[tuple[str, int, int]]:
    """Per-CU (label, cash, due) for piles that should show the canned line."""
    rows: list[tuple[str, int, int]] = []
    for pile, cash in (cash_by_cu or {}).items():
        pile_bills = [b for b in (bills or []) if bill_cash_pile(b) == pile]
        due = canned_cash_bills_cents(
            pile_bills,
            txns,
            as_of,
            hardcap_cents=hardcap_cents,
            days_in_period=days_in_period,
            cash_cents=cash,
            exclude_pending=exclude_pending,
            fuzzy=fuzzy,
            fuzzy_amount_tol_cents=fuzzy_amount_tol_cents,
            fuzzy_day_slop=fuzzy_day_slop,
            payment_grace_days=payment_grace_days,
        )
        if due <= 0:
            continue
        rows.append((CU_PILE_LABELS.get(pile, pile.title()), cash, due))
    return rows


def effective_hardcap_cents(cfg: dict[str, Any], as_of: date) -> int:
    """Resolve hardcap_cents for as_of, honoring any dated hardcap_schedule entries."""
    cap = int(cfg.get("hardcap_cents") or 0)
    best_date: date | None = None
    best_cap: int | None = None
    for row in cfg.get("hardcap_schedule") or []:
        if not isinstance(row, dict):
            continue
        raw_date = str(row.get("effective_from") or "").strip()
        if not raw_date or row.get("hardcap_cents") is None:
            continue
        try:
            eff = parse_ymd(raw_date)
        except ValueError:
            continue
        if eff <= as_of and (best_date is None or eff >= best_date):
            best_date = eff
            best_cap = int(row["hardcap_cents"])
    return best_cap if best_cap is not None else cap


def cash_bills_alert(
    cfg: dict[str, Any],
    txns: list[Transaction] | None,
    as_of: date,
    *,
    cash_cents: int | None = None,
    snap: BudgetSnapshot | None = None,
    balances: dict[str, Any] | None = None,
) -> AlertEvent | None:
    """Once-daily interrupt when any CU checking < COVER_MULT × that CU's dues.

    3d 200% both (2026-09-20): same bar as canned. Start 3d before due; stay
    until the named post clears (grace cap). Bills default to NorCal. Alliant
    only alerts once a bill is tagged `institution: alliant`. Empty Alliant
    with no Alliant bills stays silent.
    """
    if not bool(cfg.get("cash_bills_notify")):
        return None
    piles = checking_cash_by_cu(balances) if balances is not None else {}
    if not piles and cash_cents is not None:
        piles = {"norcal": cash_cents}
    if not piles:
        return None
    days = int(snap.days_in_period) if snap is not None else 30
    cap = int(snap.hardcap_cents) if snap is not None else effective_hardcap_cents(cfg, as_of)
    shown = canned_cash_bills_by_cu(
        cfg.get("bills"),
        txns,
        as_of,
        hardcap_cents=cap,
        days_in_period=days,
        cash_by_cu=piles,
        exclude_pending=bool(cfg.get("exclude_pending", True)),
        fuzzy=bool(cfg.get("bill_fuzzy_match", True)),
        fuzzy_amount_tol_cents=int(cfg.get("bill_fuzzy_amount_tol_cents", 100)),
        fuzzy_day_slop=int(cfg.get("bill_fuzzy_day_slop", 2)),
        payment_grace_days=int(cfg.get("bill_payment_grace_days", 40)),
    )
    cover = CASH_BILLS_COVER_MULT
    short = [
        (lab, cash, due)
        for lab, cash, due in shown
        if cash < int(round(cover * due))
    ]
    if not short:
        return None
    labels = [lab for lab, _, _ in short]
    cash0, due0 = short[0][1], short[0][2]
    return AlertEvent(
        kind="cash_short",
        subject=cash_short_subject(
            cash0,
            due0,
            label=labels[0],
            extra_labels=labels[1:],
        ),
        body=cash_short_body(short, horizon_days=CASH_BILLS_HORIZON_DAYS),
        key=f"cash_short|{as_of.isoformat()}",
        payload={
            "push_priority": 1,
            "interrupt": True,
            "piles": [
                {"label": lab, "cash_cents": cash, "bills_cents": due}
                for lab, cash, due in short
            ],
        },
    )


def parse_ym(raw: Any) -> tuple[int, int] | None:
    """Parse 'YYYY-MM' into (year, month) or return None."""
    text = str(raw or "").strip()
    if len(text) < 7 or text[4] != "-":
        return None
    try:
        year = int(text[:4])
        month = int(text[5:7])
    except ValueError:
        return None
    if month < 1 or month > 12:
        return None
    return year, month


def reserve_months_elapsed(reserve: dict[str, Any], as_of: date) -> int:
    """Inclusive months accrued from start_month through as_of's month."""
    ym = parse_ym(reserve.get("start_month"))
    if ym is None:
        return 1
    sy, sm = ym
    months = (as_of.year - sy) * 12 + (as_of.month - sm) + 1
    return max(0, months)


def reserve_matches_txn(reserve: dict[str, Any], tx: Transaction) -> bool:
    """True when non-transfer spend matches the reserve's merchant/name or category pattern."""
    if tx.transfer or looks_like_transfer(
        name=tx.name,
        merchant_name=tx.merchant_name,
        category=tx.category,
        institution=tx.institution,
        amount_cents=tx.amount_cents,
    ):
        return False
    confirmed = reserve.get("confirmed_txn_ids") or []
    if confirmed:
        confirmed_set = {str(x) for x in confirmed}
        if str(tx.id) in confirmed_set or (
            tx.pending_transaction_id and str(tx.pending_transaction_id) in confirmed_set
        ):
            return True
    raw_nb = reserve.get("not_before")
    if raw_nb:
        try:
            if parse_ymd(tx.date) < parse_ymd(str(raw_nb)):
                return False
        except ValueError:
            pass
    pat = str(reserve.get("match") or "").strip()
    cat_pat = str(reserve.get("category_match") or "").strip()
    if not pat and not cat_pat:
        return False
    if pat:
        blob = f"{tx.merchant_name or ''} {tx.name or ''}"
        try:
            if re.search(pat, blob, re.I):
                return True
        except re.error:
            pass
    if cat_pat:
        try:
            if re.search(cat_pat, tx.category or "", re.I):
                return True
        except re.error:
            pass
    return False


def reserve_soft_matches_txn(reserve: dict[str, Any], tx: Transaction) -> bool:
    """True when spend matches a reserve's soft_match regex (for Photon y/n confirmation)."""
    if tx.transfer or looks_like_transfer(
        name=tx.name,
        merchant_name=tx.merchant_name,
        category=tx.category,
        institution=tx.institution,
        amount_cents=tx.amount_cents,
    ):
        return False
    if int(tx.amount_cents) <= 0:
        return False
    raw_nb = reserve.get("not_before")
    if raw_nb:
        try:
            if parse_ymd(tx.date) < parse_ymd(str(raw_nb)):
                return False
        except ValueError:
            pass
    min_cents = int(reserve.get("soft_match_min_cents") or 0)
    if min_cents > 0 and int(tx.amount_cents) < min_cents:
        return False
    pat = str(reserve.get("soft_match") or "").strip()
    if not pat:
        return False
    blob = f"{tx.merchant_name or ''} {tx.name or ''}"
    try:
        return bool(re.search(pat, blob, re.I))
    except re.error:
        return False


def reserve_carryover(reserve: dict[str, Any]) -> bool:
    """Whether unspent reserve allowance carries over across months (default True)."""
    val = reserve.get("carryover", True)
    return True if val is None else bool(val)


def _subtract_months(year: int, month: int, n: int) -> tuple[int, int]:
    total = (year * 12 + (month - 1)) - n
    return divmod(total, 12)[0], (total % 12) + 1


def effective_reserve_monthly_cents(
    reserve: dict[str, Any],
    txns: list[Transaction] | None,
    as_of: date,
    *,
    exclude_pending: bool = True,
) -> int:
    """Resolve monthly reserve cents: static monthly_cents or N-month completed rolling average."""
    rolling_months = int(reserve.get("rolling_avg_months") or 0)
    if rolling_months > 0:
        month_start = date(as_of.year, as_of.month, 1)
        sy, sm = _subtract_months(as_of.year, as_of.month, rolling_months)
        win_start = date(sy, sm, 1)
        total = 0
        for t in txns or []:
            if not counts_as_spend(t, exclude_pending=exclude_pending):
                continue
            if not reserve_matches_txn(reserve, t):
                continue
            d = parse_ymd(t.date)
            if win_start <= d < month_start:
                total += int(t.amount_cents)
        if total > 0:
            return int(round(total / rolling_months))
    return max(0, int(reserve.get("monthly_cents") or 0))


def evaluate_reserves(
    reserves: list[dict[str, Any]] | None,
    txns: list[Transaction] | None,
    as_of: date,
    *,
    exclude_pending: bool = True,
) -> list[dict[str, Any]]:
    """Compute separate monthly sinking-fund / pre-deduction reserve balances without double-counting transfers."""
    out: list[dict[str, Any]] = []
    month_start = date(as_of.year, as_of.month, 1)
    tx_list = txns or []
    for r in reserves or []:
        if not isinstance(r, dict):
            continue
        monthly = effective_reserve_monthly_cents(r, tx_list, as_of, exclude_pending=exclude_pending)
        if monthly <= 0:
            continue
        carryover = reserve_carryover(r)
        initial = int(r.get("initial_cents") or 0) if carryover else 0
        ym = parse_ym(r.get("start_month"))
        start_month = f"{ym[0]:04d}-{ym[1]:02d}" if ym else None
        start_date = date(ym[0], ym[1], 1) if ym else month_start
        raw_months = reserve_months_elapsed(r, as_of)
        months = (1 if raw_months > 0 else 0) if not carryover else raw_months
        accrued = initial + (months * monthly)
        accrued_before_month = (
            (initial + max(0, months - 1) * monthly if months > 0 else 0)
            if carryover
            else 0
        )
        spent_before_month = 0
        spent_month = 0
        if months > 0:
            for t in tx_list:
                if not counts_as_spend(t, exclude_pending=exclude_pending):
                    continue
                if not reserve_matches_txn(r, t):
                    continue
                d = parse_ymd(t.date)
                if d < start_date or d > as_of:
                    continue
                if d < month_start:
                    if carryover:
                        spent_before_month += int(t.amount_cents)
                else:
                    spent_month += int(t.amount_cents)
        spent_total = spent_before_month + spent_month
        available_prior = max(0, accrued_before_month - spent_before_month) if carryover else 0
        drawn_prior = min(max(0, spent_month), available_prior)
        unoffset_month_spend = max(0, spent_month) - drawn_prior
        month_remaining = max(0, monthly - unoffset_month_spend) if months > 0 else 0
        balance_cents = (accrued - spent_total) if carryover else month_remaining
        entry: dict[str, Any] = {
            "id": str(r.get("id") or r.get("name") or "reserve"),
            "name": str(r.get("name") or r.get("id") or "Reserve"),
            "monthly_cents": monthly,
            "start_month": start_month,
            "months_elapsed": months,
            "accrued_cents": accrued,
            "spent_cents": spent_total,
            "spent_this_month_cents": spent_month,
            "drawn_prior_cents": drawn_prior,
            "month_remaining_cents": month_remaining,
            "balance_cents": balance_cents,
        }
        if not carryover:
            entry["carryover"] = False
        if int(r.get("rolling_avg_months") or 0) > 0:
            entry["rolling_avg_months"] = int(r["rolling_avg_months"])
        out.append(entry)
    return out


def reserve_spend_offset_cents(
    reserves: list[dict[str, Any]] | None,
    txns: list[Transaction] | None,
    period_start: date,
    period_end: date,
    as_of: date,
    *,
    exclude_pending: bool = True,
) -> int:
    """Portion of in-period reserve-matched spend covered by prior months' accrued balance."""
    total_offset = 0
    month_start = date(as_of.year, as_of.month, 1)
    eff_end = min(period_end, as_of)
    tx_list = txns or []
    for r in reserves or []:
        if not isinstance(r, dict):
            continue
        if not reserve_carryover(r):
            continue
        monthly = effective_reserve_monthly_cents(r, tx_list, as_of, exclude_pending=exclude_pending)
        if monthly <= 0:
            continue
        months = reserve_months_elapsed(r, as_of)
        if months <= 0:
            continue
        initial = int(r.get("initial_cents") or 0)
        ym = parse_ym(r.get("start_month"))
        start_date = date(ym[0], ym[1], 1) if ym else month_start
        accrued_before_month = initial + max(0, months - 1) * monthly
        spent_before_period = 0
        spent_in_period = 0
        for t in tx_list:
            if not counts_as_spend(t, exclude_pending=exclude_pending):
                continue
            if not reserve_matches_txn(r, t):
                continue
            d = parse_ymd(t.date)
            if d < start_date or d > eff_end:
                continue
            if d < period_start:
                spent_before_period += int(t.amount_cents)
            else:
                spent_in_period += int(t.amount_cents)
        available_prior = max(0, accrued_before_month - spent_before_period)
        total_offset += min(max(0, spent_in_period), available_prior)
    return total_offset


def reserve_matched_spend_cents(
    reserves: list[dict[str, Any]] | None,
    txns: list[Transaction] | None,
    period_start: date,
    period_end: date,
    *,
    exclude_pending: bool = True,
    as_of: date | None = None,
) -> int:
    """Raw countable spend in [period_start, period_end] matching any active reserve."""
    ref = as_of or period_end
    active = [
        r for r in (reserves or [])
        if isinstance(r, dict)
        and effective_reserve_monthly_cents(r, txns, ref, exclude_pending=exclude_pending) > 0
    ]
    if not active:
        return 0
    total = 0
    for t in txns or []:
        if not counts_as_spend(t, exclude_pending=exclude_pending):
            continue
        d = parse_ymd(t.date)
        if not (period_start <= d <= period_end):
            continue
        if any(reserve_matches_txn(r, t) for r in active):
            total += int(t.amount_cents)
    return total


def reserves_month_remaining_cents(
    reserves: list[dict[str, Any]] | None,
    txns: list[Transaction] | None,
    as_of: date,
    *,
    exclude_pending: bool = True,
) -> int:
    """Remaining monthly reserve set-asides not yet covered by matching spend this month."""
    return sum(
        int(item["month_remaining_cents"])
        for item in evaluate_reserves(reserves, txns, as_of, exclude_pending=exclude_pending)
    )


def reserves_safe_to_spend_deduction_cents(
    reserves: list[dict[str, Any]] | None,
    txns: list[Transaction] | None,
    as_of: date,
    *,
    period_kind: str = "calendar",
    window_end: date | None = None,
    exclude_pending: bool = True,
) -> int:
    """Reserve deduction for safe-to-spend.

    Formal carryover reserves deduct remaining monthly set-aside.
    Non-carrying ephemeral rolling reserves in rolling_30d mode deduct only the
    upcoming window share (future_days / cal_days * rolling_avg), avoiding
    double-counting past actuals already inside spend_to_date.
    """
    total = 0
    cal_days = month_end(as_of).day
    future_days = max(0, (window_end - as_of).days) if window_end is not None else 0
    for item in evaluate_reserves(reserves, txns, as_of, exclude_pending=exclude_pending):
        if (
            item.get("carryover", True) is False
            and period_kind == "rolling_30d"
            and window_end is not None
        ):
            total += int(round(int(item["monthly_cents"]) * future_days / cal_days))
        else:
            total += int(item["month_remaining_cents"])
    return total


def safe_to_spend_cents(
    hardcap_cents: int,
    spend_to_date: int,
    bills: list[dict[str, Any]] | None = None,
    goals: list[dict[str, Any]] | None = None,
    txns: list[Transaction] | None = None,
    period_start: date | None = None,
    period_end: date | None = None,
    exclude_pending: bool = True,
    as_of: date | None = None,
    *,
    period_kind: str = "calendar",
    horizon_days: int = 7,
    fuzzy: bool = True,
    window_end: date | None = None,
    arrears_lookback_months: int = 6,
    payment_grace_days: int = 21,
    reserves: list[dict[str, Any]] | None = None,
) -> int:
    """Hardcap − spend − remaining bill reserves − goals − monthly reserve set-asides.

    Bill reserves clear once matched (exact or fuzzy); arrears stack unpaid months.
    """
    reserved = effective_bills_reserve_cents(
        bills,
        txns,
        period_start,
        period_end,
        exclude_pending,
        as_of=as_of or period_end,
        period_kind=period_kind,
        horizon_days=horizon_days,
        fuzzy=fuzzy,
        window_end=window_end,
        arrears_lookback_months=arrears_lookback_months,
        payment_grace_days=payment_grace_days,
    )
    for g in goals or []:
        reserved += int(g.get("amount_cents") or 0)
    if reserves:
        ref = as_of or period_end or period_start
        if ref is not None:
            reserved += reserves_safe_to_spend_deduction_cents(
                reserves,
                txns,
                ref,
                period_kind=period_kind,
                window_end=window_end,
                exclude_pending=exclude_pending,
            )
        else:
            for r in reserves:
                reserved += max(0, int((r or {}).get("monthly_cents") or 0))
    return hardcap_cents - spend_to_date - reserved


def pace_ratio(
    spend_to_date: int,
    hardcap_cents: int,
    days_elapsed: float,
    days_in_period: float,
    *,
    bills_reserved_cents: int = 0,
) -> float:
    """Pace = committed / pro-rated hardcap.

    **v2:** committed = spend + remaining bill reserves (pre-charged).
    Hardcap breach uses the same spend figure (annual bills already 1/12-amortized).
    """
    if hardcap_cents <= 0 or days_in_period <= 0:
        return 0.0
    expected = hardcap_cents * (days_elapsed / days_in_period)
    if expected < 1:
        expected = 1.0
    committed = int(spend_to_date) + max(0, int(bills_reserved_cents or 0))
    return committed / expected


def money(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    c = abs(cents)
    return f"{sign}${c // 100:,}.{c % 100:02d}"


@dataclass
class BudgetSnapshot:
    as_of: date
    period_start: date
    period_end: date
    days_in_period: int
    days_elapsed: int
    hardcap_cents: int
    spend_to_date: int
    remaining_cents: int
    pct: float
    pace_ratio: float
    safe_to_spend_cents: int
    risk: str  # ok | warn | breach
    top_merchants: list[tuple[str, int]] = field(default_factory=list)
    period_kind: str = "calendar"  # calendar | rolling_30d
    # Spend window may be tighter than period_end (rolling includes future days).
    spend_through: date | None = None
    # Pace v2: unposted bill reserves pre-charged into committed/pace
    bills_reserved_cents: int = 0
    committed_cents: int = 0  # spend_to_date + bills_reserved_cents
    # Positive => ahead of spend schedule (over pace); negative => under pace.
    days_off_pace: float = 0.0
    # Reserve-smoothed pace: replaces lumpy reserve-matched spend with steady monthly accrual.
    discretionary_days_off_pace: float | None = None
    reserves_reserved_cents: int = 0
    reserves_offset_cents: int = 0
    reserves: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "period_kind": self.period_kind,
            "period_start": self.period_start.isoformat(),
            "period_end": self.period_end.isoformat(),
            "spend_through": (self.spend_through or min(self.as_of, self.period_end)).isoformat(),
            "days_in_period": self.days_in_period,
            "days_elapsed": self.days_elapsed,
            "hardcap_cents": self.hardcap_cents,
            "spend_to_date": self.spend_to_date,
            "bills_reserved_cents": self.bills_reserved_cents,
            "reserves_reserved_cents": self.reserves_reserved_cents,
            "reserves_offset_cents": self.reserves_offset_cents,
            "committed_cents": self.committed_cents,
            "remaining_cents": self.remaining_cents,
            "pct": round(self.pct, 4),
            "pace_ratio": round(self.pace_ratio, 4),
            "days_off_pace": round(self.days_off_pace, 2),
            **(
                {"discretionary_days_off_pace": round(self.discretionary_days_off_pace, 2)}
                if self.discretionary_days_off_pace is not None
                else {}
            ),
            "safe_to_spend_cents": self.safe_to_spend_cents,
            "risk": self.risk,
            "reserves": self.reserves,
            "top_merchants": [
                {"name": n, "amount_cents": c} for n, c in self.top_merchants
            ],
        }


def days_off_pace(
    committed_cents: int,
    hardcap_cents: int,
    days_elapsed: float,
    days_in_period: float,
) -> float:
    """Days ahead (+) / under (−) linear spend schedule from committed spend.

    expected_day_index = committed / hardcap * days_in_period
    days_off = expected_day_index - days_elapsed
    e.g. +2.0 ≈ two days ahead of schedule (burning budget faster).
    """
    if hardcap_cents <= 0 or days_in_period <= 0:
        return 0.0
    expected_day = (float(committed_cents) / float(hardcap_cents)) * float(days_in_period)
    return expected_day - float(days_elapsed)


def top_merchants(
    txns: list[Transaction],
    period_start: date,
    period_end: date,
    exclude_pending: bool = True,
    n: int = 8,
    *,
    half_start: date | None = None,
    half_end: date | None = None,
    half_weight: float = 0.5,
) -> list[tuple[str, int]]:
    bag: dict[str, float] = defaultdict(float)
    for t in txns:
        if not counts_as_spend(t, exclude_pending):
            continue
        d = parse_ymd(t.date)
        if period_start <= d <= period_end:
            bag[t.display_name()] += float(t.amount_cents)
        elif (
            half_start is not None
            and half_end is not None
            and half_weight > 0.0
            and half_start <= d <= half_end
        ):
            bag[t.display_name()] += float(t.amount_cents) * float(half_weight)
    ranked = [(k, int(round(v))) for k, v in bag.items()]
    return sorted(ranked, key=lambda x: -x[1])[:n]


def evaluate_budget(
    txns: list[Transaction],
    cfg: dict[str, Any],
    as_of: date | None = None,
    *,
    period_kind: str = "calendar",
) -> BudgetSnapshot:
    """Evaluate hardcap/pace for one period window.

    period_kind:
      - calendar: calendar month PT. Hardcap stays the monthly dollar cap.
      - rolling_30d: tapered 14d back + today @ 100%, 14d further @ 50%, 7d ahead.
        Notify SSOT. Effective elapsed = 22d (15 + 14×0.5), effective window = 29d.
        Pace uses the calendar daily allotment, so the on-pace line is
        effective elapsed × that allotment.
    """
    tz = ZoneInfo(cfg.get("timezone") or "America/Los_Angeles")
    if as_of is None:
        as_of = datetime.now(tz).date()
    kind = (period_kind or "calendar").strip().lower()
    full_start: date | None = None
    half_start: date | None = None
    half_end: date | None = None
    half_weight: float = 0.0
    if kind in ("rolling", "rolling_30d", "rolling30", "r30"):
        kind = "rolling_30d"
        past = int(cfg.get("rolling_past_days", 14))
        half_past = int(cfg.get("rolling_half_past_days", 14))
        half_weight = float(cfg.get("rolling_half_weight", 0.5))
        future = int(cfg.get("rolling_future_days", 8))
        start, end, days_in, days_elapsed = period_bounds_rolling(
            as_of, past, future, half_past_days=half_past, half_weight=half_weight
        )
        full_start = as_of - timedelta(days=past)
        if half_past > 0 and half_weight > 0.0:
            half_end = full_start - timedelta(days=1)
            half_start = full_start - timedelta(days=half_past)
        eff_elapsed = float(past + 1) + float(half_past) * half_weight
        eff_days_in = eff_elapsed + float(future - 1)
    else:
        kind = "calendar"
        start, end, days_in, days_elapsed = period_bounds(as_of)
        eff_elapsed = float(days_elapsed)
        eff_days_in = float(days_in)

    monthly_cap = effective_hardcap_cents(cfg, as_of)
    if kind == "rolling_30d":
        # Daily allotment is the calendar month's, not monthly_cap / rolling length.
        # hardcap = daily × effective window length keeps days_off = committed/daily − eff_elapsed,
        # so the on-pace committed amount is eff_elapsed × daily.
        cal_days = month_end(as_of).day
        hardcap = int(round(monthly_cap * eff_days_in / cal_days))
    else:
        hardcap = monthly_cap
    exclude_pending = bool(cfg.get("exclude_pending", True))
    # Unused for calendar (rest-of-month). Kept so callers/config still parse.
    horizon = int(cfg.get("bill_horizon_days_calendar", 7) or 0)
    fuzzy = bool(cfg.get("bill_fuzzy_match", True))
    fuzzy_tol = int(cfg.get("bill_fuzzy_amount_tol_cents", 100))
    fuzzy_slop = int(cfg.get("bill_fuzzy_day_slop", 2))
    arrears_months = int(cfg.get("bill_arrears_lookback_months", 6))
    pay_grace = int(cfg.get("bill_payment_grace_days", 21))
    # Spend only through as_of (never count future dates in a centered window).
    # Known annual bills count 1/12 in the charge month (timing spread).
    spend_through = min(as_of, end)
    if kind == "rolling_30d" and full_start is not None and half_start is not None and half_end is not None:
        full_raw = spend_in_period(txns, full_start, spend_through, exclude_pending)
        full_ann = annual_spend_overage_cents(
            txns,
            cfg.get("bills"),
            full_start,
            spend_through,
            exclude_pending,
            fuzzy_amount_tol_cents=fuzzy_tol,
        )
        full_res_off = reserve_spend_offset_cents(
            cfg.get("reserves"),
            txns,
            full_start,
            spend_through,
            as_of,
            exclude_pending=exclude_pending,
        )
        half_raw = spend_in_period(txns, half_start, half_end, exclude_pending)
        half_ann = annual_spend_overage_cents(
            txns,
            cfg.get("bills"),
            half_start,
            half_end,
            exclude_pending,
            fuzzy_amount_tol_cents=fuzzy_tol,
        )
        half_res_off = reserve_spend_offset_cents(
            cfg.get("reserves"),
            txns,
            half_start,
            half_end,
            as_of,
            exclude_pending=exclude_pending,
        )
        full_net = full_raw - full_ann - full_res_off
        half_net = half_raw - half_ann - half_res_off
        spend = int(round(full_net + half_weight * half_net))
        reserves_offset = int(round(full_res_off + half_weight * half_res_off))
        full_res_matched = reserve_matched_spend_cents(
            cfg.get("reserves"),
            txns,
            full_start,
            spend_through,
            exclude_pending=exclude_pending,
            as_of=as_of,
        )
        half_res_matched = reserve_matched_spend_cents(
            cfg.get("reserves"),
            txns,
            half_start,
            half_end,
            exclude_pending=exclude_pending,
            as_of=as_of,
        )
        weighted_res_net = (full_res_matched - full_res_off) + half_weight * (
            half_res_matched - half_res_off
        )
    else:
        spend = spend_in_period(txns, start, spend_through, exclude_pending)
        spend -= annual_spend_overage_cents(
            txns,
            cfg.get("bills"),
            start,
            spend_through,
            exclude_pending,
            fuzzy_amount_tol_cents=fuzzy_tol,
        )
        reserves_offset = reserve_spend_offset_cents(
            cfg.get("reserves"),
            txns,
            start,
            spend_through,
            as_of,
            exclude_pending=exclude_pending,
        )
        spend -= reserves_offset
        res_matched = reserve_matched_spend_cents(
            cfg.get("reserves"),
            txns,
            start,
            spend_through,
            exclude_pending=exclude_pending,
            as_of=as_of,
        )
        weighted_res_net = float(res_matched - reserves_offset)
    remaining = hardcap - spend
    pct = (spend / hardcap) if hardcap else 0.0
    # Bills: arrears stack + horizon/window upcoming
    bills_reserved = effective_bills_reserve_cents(
        cfg.get("bills"),
        txns,
        start,
        spend_through,
        exclude_pending,
        as_of=as_of,
        period_kind=kind,
        horizon_days=horizon,
        fuzzy=fuzzy,
        fuzzy_amount_tol_cents=fuzzy_tol,
        fuzzy_day_slop=fuzzy_slop,
        window_end=end,
        arrears_lookback_months=arrears_months,
        payment_grace_days=pay_grace,
    )
    committed = spend + bills_reserved
    pr = pace_ratio(
        spend,
        hardcap,
        eff_elapsed,
        eff_days_in,
        bills_reserved_cents=bills_reserved,
    )
    reserves_summary = evaluate_reserves(
        cfg.get("reserves"), txns, as_of, exclude_pending=exclude_pending
    )
    reserves_reserved = sum(int(r["month_remaining_cents"]) for r in reserves_summary)
    sts = safe_to_spend_cents(
        hardcap,
        spend,
        cfg.get("bills"),
        cfg.get("goals"),
        txns=txns,
        period_start=start,
        period_end=spend_through,
        exclude_pending=exclude_pending,
        as_of=as_of,
        period_kind=kind,
        horizon_days=horizon,
        fuzzy=fuzzy,
        window_end=end,
        arrears_lookback_months=arrears_months,
        payment_grace_days=pay_grace,
        reserves=cfg.get("reserves"),
    )
    dop = days_off_pace(committed, hardcap, eff_elapsed, eff_days_in)
    reserves_monthly_total = sum(
        effective_reserve_monthly_cents(r, txns, as_of, exclude_pending=exclude_pending)
        for r in (cfg.get("reserves") or [])
        if isinstance(r, dict)
    )
    disc_dop: float | None = None
    if reserves_monthly_total > 0 and hardcap > 0:
        cal_days_ref = month_end(as_of).day
        reserves_allotted = reserves_monthly_total * (eff_elapsed / cal_days_ref)
        disc_committed = int(round((spend - weighted_res_net) + reserves_allotted + bills_reserved))
        disc_dop = days_off_pace(disc_committed, hardcap, eff_elapsed, eff_days_in)

    # Pro-rated lines use **committed** (spend + unposted bills) for pace risk.
    month_frac = eff_elapsed / max(eff_days_in, 1.0)
    expected = hardcap * month_frac
    soft_pace = float(cfg.get("soft_pace_frac", 0.90))
    abs_soft = float(cfg.get("hardcap_warn_pct", 0.90))  # absolute % of full hardcap
    soft_line = soft_pace * expected
    committed_pct = (committed / hardcap) if hardcap else 0.0
    if kind == "rolling_30d":
        # Loud state is N days ahead, not a dollar-cap crossing.
        whole = pace_days_signed(
            BudgetSnapshot(
                as_of=as_of,
                period_start=start,
                period_end=end,
                days_in_period=days_in,
                days_elapsed=days_elapsed,
                hardcap_cents=hardcap,
                spend_to_date=spend,
                remaining_cents=hardcap - spend,
                pct=(spend / hardcap) if hardcap else 0.0,
                pace_ratio=0.0,
                safe_to_spend_cents=0,
                risk="ok",
                committed_cents=committed,
                days_off_pace=dop,
            )
        )
        loud = int(cfg.get("pace_loud_days", 5))
        loud_days = _round_half_away(float(disc_dop)) if disc_dop is not None else whole
        if whole >= 1 and loud_days >= loud:
            risk = "breach"
        elif whole >= 1:
            risk = "warn"
        else:
            risk = "ok"
    elif spend >= hardcap:
        risk = "breach"
    elif (month_frac > 0 and committed_pct > month_frac) or pct >= abs_soft or (
        expected > 0 and committed >= soft_line
    ):
        risk = "warn"
    else:
        risk = "ok"

    return BudgetSnapshot(
        as_of=as_of,
        period_start=start,
        period_end=end,
        days_in_period=days_in,
        days_elapsed=days_elapsed,
        hardcap_cents=hardcap,
        spend_to_date=spend,
        remaining_cents=remaining,
        pct=pct,
        pace_ratio=pr,
        safe_to_spend_cents=sts,
        risk=risk,
        top_merchants=top_merchants(
            txns,
            full_start if (kind == "rolling_30d" and full_start is not None) else start,
            spend_through,
            exclude_pending,
            half_start=half_start if kind == "rolling_30d" else None,
            half_end=half_end if kind == "rolling_30d" else None,
            half_weight=half_weight if kind == "rolling_30d" else 0.0,
        ),
        period_kind=kind,
        spend_through=spend_through,
        bills_reserved_cents=bills_reserved,
        committed_cents=committed,
        days_off_pace=dop,
        discretionary_days_off_pace=disc_dop,
        reserves_reserved_cents=reserves_reserved,
        reserves_offset_cents=reserves_offset,
        reserves=reserves_summary,
    )


def evaluate_budget_both(
    txns: list[Transaction],
    cfg: dict[str, Any],
    as_of: date | None = None,
) -> dict[str, BudgetSnapshot]:
    """Calendar month plus the rolling window. Photon and pushes use rolling."""
    cal = evaluate_budget(txns, cfg, as_of=as_of, period_kind="calendar")
    roll = evaluate_budget(txns, cfg, as_of=as_of, period_kind="rolling_30d")
    return {"calendar": cal, "rolling_30d": roll}


def pending_spend_count(
    txns: list[Transaction],
    period_start: date,
    period_end: date,
) -> int:
    """Count of spend-like pending rows in the closed period."""
    return sum(1 for _cents in _pending_spend_rows(txns, period_start, period_end))


def pending_spend_cents(
    txns: list[Transaction],
    period_start: date,
    period_end: date,
) -> int:
    """Spend-like pending cents in the closed period (nets leftover)."""
    return sum(_pending_spend_rows(txns, period_start, period_end))


def _pending_spend_rows(
    txns: list[Transaction],
    period_start: date,
    period_end: date,
) -> list[int]:
    out: list[int] = []
    for t in txns:
        if not t.pending:
            continue
        if t.amount_cents <= 0:
            continue
        if not counts_as_spend(t, exclude_pending=False):
            continue
        d = parse_ymd(t.date)
        if period_start <= d <= period_end:
            out.append(int(t.amount_cents))
    return out


def eom_leftover_event(
    snap: BudgetSnapshot,
    *,
    pending_spend_count: int = 0,
    pending_spend_cents: int = 0,
) -> AlertEvent | None:
    """One-shot EOM leftover congrats. leftover = calendar STS − pending spend."""
    leftover = int(snap.safe_to_spend_cents) - max(0, int(pending_spend_cents))
    if leftover <= 0:
        return None
    period = snap.period_start.strftime("%Y-%m")
    return AlertEvent(
        kind="eom_leftover",
        subject=eom_leftover_subject(leftover),
        body=eom_leftover_body(snap, leftover, pending_spend_count),
        key=f"eom_leftover|{period}",
        payload={
            **snap.to_dict(),
            "leftover_cents": leftover,
            "pending_spend_count": pending_spend_count,
            "pending_spend_cents": int(pending_spend_cents),
            "push_priority": 0,
            "interrupt": False,
        },
    )


def _category_name(tx: Transaction) -> str:
    return (tx.category or "").strip() or "Uncategorized"


def _more_than_mult(cur: int, prior: int, mult: float) -> bool:
    """True when cur is strictly greater than mult × prior.

    A non-positive prior is not a baseline. The caller’s dollar floor is
    the whole test (a quiet month, or a month that netted a refund).
    """
    if prior <= 0:
        return True
    return cur * 1000 > int(round(prior * mult * 1000))


def _category_totals(
    txns: list[Transaction],
    start: date,
    end: date,
    *,
    exclude_pending: bool,
    skip_ids: set[str],
) -> dict[str, int]:
    bag: dict[str, int] = defaultdict(int)
    for t in txns:
        if t.id in skip_ids or not counts_as_spend(t, exclude_pending):
            continue
        d = parse_ymd(t.date)
        if start <= d <= end:
            bag[_category_name(t)] += t.amount_cents
    return bag


def detect_anomalies(
    txns: list[Transaction],
    cfg: dict[str, Any],
    as_of: date | None = None,
    since: date | None = None,
) -> list[AlertEvent]:
    """Flag a category once a month when the month is over $50 and more than
    50% above that category’s prior calendar month.

    The current figure is month-to-date. The baseline is the full prior
    month, not a projection and not a week. In-band annual cash pulls stay
    out. A category is considered only when a counted txn lands on or after
    `since`, so a quiet poll does not backfill a crossing from earlier in
    the month.
    """
    tz = ZoneInfo(cfg.get("timezone") or "America/Los_Angeles")
    if as_of is None:
        as_of = datetime.now(tz).date()
    an = cfg.get("anomaly") or {}
    min_month = int(an.get("min_month_cents", 5000))
    mult = float(an.get("prior_month_mult", 1.5))
    exclude_pending = bool(cfg.get("exclude_pending", True))
    period = as_of.strftime("%Y-%m")
    if since is None:
        since = as_of - timedelta(days=1)

    annual_ids = annual_in_band_txn_ids(
        cfg.get("bills"),
        txns,
        exclude_pending=exclude_pending,
        fuzzy_amount_tol_cents=int(cfg.get("bill_fuzzy_amount_tol_cents", 100)),
    )
    cur_start = date(as_of.year, as_of.month, 1)
    prior_end = prior_month_end(as_of)
    prior_start = date(prior_end.year, prior_end.month, 1)
    current = _category_totals(
        txns,
        cur_start,
        as_of,
        exclude_pending=exclude_pending,
        skip_ids=annual_ids,
    )
    prior = _category_totals(
        txns,
        prior_start,
        prior_end,
        exclude_pending=exclude_pending,
        skip_ids=annual_ids,
    )

    touched: set[str] = set()
    for t in txns:
        if t.id in annual_ids or not counts_as_spend(t, exclude_pending):
            continue
        d = parse_ymd(t.date)
        if since <= d <= as_of:
            touched.add(_category_name(t))
    if not touched:
        return []

    alerts: list[AlertEvent] = []
    for cat in sorted(touched):
        cur = current.get(cat, 0)
        prev = prior.get(cat, 0)
        if cur <= min_month or not _more_than_mult(cur, prev, mult):
            continue
        shown_prior = prev if prev > 0 else 0
        ratio = round(cur / prev, 2) if prev > 0 else None
        alerts.append(
            AlertEvent(
                kind="anomaly",
                subject=anomaly_subject(cat, cur),
                body=anomaly_body(cat, cur, shown_prior),
                key=f"anomaly|{period}|{cat}",
                payload={
                    "category": cat,
                    "amount_cents": cur,
                    "prior_cents": prev,
                    "ratio": ratio,
                    "month": period,
                    "push_priority": 0,  # soft: respects quiet hours
                },
            )
        )
    return alerts


# SuperGrok plan is $30. ±10% matches the SaaS tax band, not the
# named-subscription follow band (larger of $10 or 10%).
# A pack ($5 / $10 / $20 / $25) stays in the month it posted.
_XAI_CARD_RE = re.compile(r"\bgrok\b|\bxai\b|\bx\.ai\b", re.I)
XAI_PLAN_MIN_CENTS = 2700
XAI_PLAN_MAX_CENTS = 3300
XAI_PLAN_SHIFT_DAY = 28


def xai_card_post(tx: Transaction) -> bool:
    """Card money to xAI. Excluded twins stay out. A transfer flag does not."""
    if tx.excluded or tx.amount_cents <= 0:
        return False
    blob = f"{tx.merchant_name or ''} {tx.name or ''}"
    return bool(_XAI_CARD_RE.search(blob))


def xai_attributed_period(tx: Transaction) -> str:
    """Calendar month. A ~$30 plan post on day 28–31 belongs to the next month.

    September 2026 posted the September plan on the 1st and the October plan
    on the 30th. Shifting that second post keeps September at one plan bill.
    """
    d = parse_ymd(tx.date)
    if (
        d.day >= XAI_PLAN_SHIFT_DAY
        and XAI_PLAN_MIN_CENTS <= tx.amount_cents <= XAI_PLAN_MAX_CENTS
    ):
        year = d.year + (1 if d.month == 12 else 0)
        month = 1 if d.month == 12 else d.month + 1
        return f"{year:04d}-{month:02d}"
    return f"{d.year:04d}-{d.month:02d}"


def detect_xai_month(
    txns: list[Transaction],
    cfg: dict[str, Any],
    as_of: date | None = None,
) -> list[AlertEvent]:
    """One review when this calendar month's xAI card total is over $50.

    Current month only. Later charges in a month already reviewed do not
    create a second event key. Send-time dedup is what makes it once.
    """
    tz = ZoneInfo(cfg.get("timezone") or "America/Los_Angeles")
    if as_of is None:
        as_of = datetime.now(tz).date()
    if cfg.get("xai_month_enabled", True) is False:
        return []
    raw_limit = cfg.get("xai_month_over_cents", 5000)
    if raw_limit is None or raw_limit is False:
        return []
    limit = int(raw_limit)
    if limit <= 0:
        return []
    exclude_pending = bool(cfg.get("exclude_pending", True))
    period = f"{as_of.year:04d}-{as_of.month:02d}"
    total = 0
    for tx in txns:
        if not xai_card_post(tx):
            continue
        if exclude_pending and tx.pending:
            continue
        if parse_ymd(tx.date) > as_of:
            continue
        if xai_attributed_period(tx) != period:
            continue
        total += tx.amount_cents
    if total <= limit:
        return []
    label = date(as_of.year, as_of.month, 1).strftime("%B")
    return [
        AlertEvent(
            kind="xai_month",
            subject=xai_month_subject(label, total),
            body=xai_month_body(label, total, limit),
            key=f"xai_month|{period}",
            payload={
                "amount_cents": total,
                "limit_cents": limit,
                "month": period,
                "push_priority": 1,
            },
        )
    ]


_CALFRESH_NON_INCOME_RE = re.compile(
    r"(credit\s*voucher|pending\s*credit/return|withdrawal\s*adjustment|"
    r"deposit\s*dividend|dividend\s*annual\s*percentage|refund|return\s*of\s*capital)",
    re.IGNORECASE,
)


def _calfresh_countable_inflow(tx: Transaction) -> bool:
    """True if a negative-amount ledger row looks like countable monthly income."""
    if tx.amount_cents >= 0:
        return False
    if tx.transfer:
        return False
    from .tax import ruling_for

    ruling = ruling_for(tx.id)
    if ruling is not None:
        return bool(ruling.counts_as_income)
    # Unruled Plaid duplicate twins on soft-closed NorCal stay excluded.
    if tx.excluded and tx.institution == "1st-northern-california-credit-union":
        return False
    name = (tx.name or tx.merchant_name or "").strip()
    if looks_like_transfer(
        name=tx.name or "",
        merchant_name=tx.merchant_name,
        category=tx.category or "",
    ):
        return False
    if _CALFRESH_NON_INCOME_RE.search(name):
        return False
    return True


def detect_calfresh_irt(
    txns: list[Transaction],
    cfg: dict[str, Any],
    as_of: date | None = None,
) -> list[AlertEvent]:
    """Email-only alert when current-month countable inflows exceed CalFresh IRT.

    Current calendar month only; deduped once per month via calfresh_irt|YYYY-MM.
    """
    tz = ZoneInfo(cfg.get("timezone") or "America/Los_Angeles")
    if as_of is None:
        as_of = datetime.now(tz).date()
    if cfg.get("calfresh_irt_enabled", True) is False:
        return []
    raw_limit = cfg.get("calfresh_irt_cents", 172_900)
    if raw_limit is None or raw_limit is False:
        return []
    limit = int(raw_limit)
    if limit <= 0:
        return []
    exclude_pending = bool(cfg.get("exclude_pending", True))
    period = f"{as_of.year:04d}-{as_of.month:02d}"
    total = 0
    rows: list[tuple[str, int, str]] = []
    for tx in txns:
        if exclude_pending and tx.pending:
            continue
        if not tx.date or not tx.date.startswith(period):
            continue
        if parse_ymd(tx.date) > as_of:
            continue
        if not _calfresh_countable_inflow(tx):
            continue
        amt = -int(tx.amount_cents)
        total += amt
        label = (tx.merchant_name or tx.name or "Deposit").strip()
        rows.append((tx.date[:10], amt, label[:80]))
    if total <= limit:
        return []
    rows.sort(key=lambda r: (r[0], -r[1]))
    month_label = date(as_of.year, as_of.month, 1).strftime("%B %Y")
    next_y = as_of.year + (1 if as_of.month == 12 else 0)
    next_m = 1 if as_of.month == 12 else as_of.month + 1
    deadline = date(next_y, next_m, 10).strftime("%B %d, %Y").replace(" 0", " ")
    phone = str(cfg.get("calfresh_irt_phone") or "(866) 663-3225")
    url = str(cfg.get("calfresh_irt_url") or "https://benefitscal.com")
    subject = (
        f"CalFresh IRT crossed in {month_label}: "
        f"${total / 100:,.2f} (limit ${limit / 100:,.2f})"
    )
    lines = [
        f"Your tracked inflows for {month_label} reached ${total / 100:,.2f}, "
        f"which is over the California CalFresh HH-of-1 Income Reporting Threshold "
        f"of ${limit / 100:,.2f}/month.",
        "",
        f"If countable gross income really crossed ${limit / 100:,.2f}, report by {deadline}:",
        f"  - Call Contra Costa County EHSD: {phone} (Mon-Fri 8:00 AM - 5:00 PM)",
        f"  - Or report online: {url} (Report a Change)",
        "",
        "Quick sanity check before calling: exclude financial aid (AB 42 / ACL 26-16), "
        "refunds, transfers, and personal-item sales below cost.",
        "",
        f"Counted deposits in {month_label}:",
    ]
    for d, amt, lbl in rows:
        lines.append(f"  - {d}: ${amt / 100:,.2f} — {lbl}")
    body = "\n".join(lines) + "\n"
    return [
        AlertEvent(
            kind="calfresh_irt",
            subject=subject,
            body=body,
            key=f"calfresh_irt|{period}",
            payload={
                "amount_cents": total,
                "limit_cents": limit,
                "month": period,
                "deadline": deadline,
                "phone": phone,
                "url": url,
                "count": len(rows),
            },
        )
    ]


def detect_savings_drain(
    txns: list[Transaction],
    cfg: dict[str, Any],
    *,
    as_of: date | None = None,
    balances: dict[str, Any] | None = None,
) -> list[AlertEvent]:
    """Alert once/month if net savings withdrawals surpass the monthly budget."""
    if not bool(cfg.get("savings_drain_enabled", True)):
        return []
    tz = ZoneInfo(cfg.get("timezone") or "America/Los_Angeles")
    ref = as_of or datetime.now(tz).date()
    limit = effective_hardcap_cents(cfg, ref)
    if limit <= 0:
        return []

    month_start = date(ref.year, ref.month, 1)
    savings_ids: set[str] = set()
    for item in (balances or {}).get("items") or []:
        for acct in item.get("accounts") or []:
            sub = str(acct.get("subtype") or "").strip().lower()
            aid = str(acct.get("account_id") or "").strip()
            if aid and sub in ("savings", "money market"):
                savings_ids.add(aid)

    net_withdrawn = 0
    for t in txns:
        if t.pending:
            continue
        d = parse_ymd(t.date)
        if not (month_start <= d <= ref):
            continue
        if savings_ids:
            if t.account_id not in savings_ids:
                continue
            if t.amount_cents > 0:
                net_withdrawn += int(t.amount_cents)
            elif t.amount_cents < 0 and t.transfer:
                # Internal transfers back into savings offset drain; external deposits do not.
                net_withdrawn += int(t.amount_cents)
        else:
            name = (t.name or "").upper()
            if not t.transfer:
                continue
            if t.amount_cents < 0 and re.search(r"TRANSFER FROM SHARE 01|FROM SAVINGS", name):
                net_withdrawn += abs(int(t.amount_cents))
            elif t.amount_cents > 0 and re.search(r"TRANSFER TO SHARE 01|TO SAVINGS", name):
                net_withdrawn -= int(t.amount_cents)

    if net_withdrawn <= limit:
        return []

    period = ref.strftime("%Y-%m")
    month_label = ref.strftime("%b")
    return [
        AlertEvent(
            kind="savings_drain",
            subject=savings_drain_subject(month_label, net_withdrawn),
            body=savings_drain_body(month_label, net_withdrawn, limit),
            key=f"savings_drain|{period}",
            payload={
                "withdrawn_cents": net_withdrawn,
                "limit_cents": limit,
                "month": period,
                "push_priority": 1,
                "interrupt": True,
            },
        )
    ]


def _pace_lines(
    snap: BudgetSnapshot, cfg: dict[str, Any]
) -> tuple[float, float, float, bool, bool]:
    """Return (month_frac, expected_cents, soft_line_cents, is_firm, is_soft).

    **Pace v2:** firm/soft use **committed** = spend + remaining bill reserves.
    Absolute hardcap soft floor still uses raw spend % of hardcap.
    """
    month_frac = snap.days_elapsed / max(snap.days_in_period, 1)
    expected = snap.hardcap_cents * month_frac
    soft_pace = float(cfg.get("soft_pace_frac", 0.90))
    abs_soft = float(cfg.get("hardcap_warn_pct", 0.90))
    soft_line = soft_pace * expected
    committed = int(
        snap.committed_cents
        if snap.committed_cents
        else snap.spend_to_date + max(0, int(snap.bills_reserved_cents or 0))
    )
    committed_pct = (committed / snap.hardcap_cents) if snap.hardcap_cents else 0.0
    # Firm: committed% of hardcap strictly greater than month% elapsed
    is_firm = snap.hardcap_cents > 0 and month_frac > 0 and committed_pct > month_frac
    # Soft: at/over 90% of pro-rated line on committed, or absolute ≥ hardcap_warn_pct of full cap on spend
    is_soft = (not is_firm) and (
        (expected > 0 and committed >= soft_line) or snap.pct >= abs_soft
    )
    return month_frac, expected, soft_line, is_firm, is_soft


def budget_alerts(
    snap: BudgetSnapshot,
    cfg: dict[str, Any],
    prev_risk: str | None = None,
    new_txn_ids: list[str] | None = None,
    new_txns: list[Transaction] | None = None,
) -> list[AlertEvent]:
    """Pace alerts on the snapshot's window (rolling, for live pushes).

    - **Firm (pri 1):** 1–4 days ahead. One push per sync.
    - **Loud (pri 2):** 5 or more days ahead, including further txns while
      still there. Same sentence as firm. Replaces the calendar dollar-cap bust.
    """
    out: list[AlertEvent] = []
    period = snap.period_start.strftime("%Y-%m")
    month_frac, expected, _soft_line, is_firm, _is_soft = _pace_lines(snap, cfg)
    firm_pri = 1
    breach_pri = 2
    ids = list(new_txn_ids or [])
    tx_by_id = {t.id: t for t in (new_txns or [])}
    if not ids and new_txns:
        ids = [t.id for t in new_txns]
    def _merchants_for(tid_list: list[str]) -> list[str]:
        names: list[str] = []
        for tid in tid_list:
            t = tx_by_id.get(tid)
            if t:
                names.append(t.display_name())
        return names

    def _batch_line(n: int, *, still_over: bool = False) -> str:
        if n <= 1:
            return ""
        if still_over:
            return f" {n} more charges landed together."
        return f" {n} new charges landed together."

    def _id_key(prefix: str, tid_list: list[str]) -> tuple[str, dict]:
        """One event for a single txn or a same-sync dump."""
        if not tid_list:
            return prefix, {}
        if len(tid_list) == 1:
            return (
                f"{prefix}|{tid_list[0]}",
                {"txn_id": tid_list[0], "txn_ids": tid_list},
            )
        return (
            f"{prefix}|batch|{tid_list[0]}",
            {
                "txn_id": tid_list[0],
                "txn_ids": tid_list,
                "batch": True,
                "also_mark_keys": [f"{prefix}|{tid}" for tid in tid_list],
            },
        )

    loud_n = int(cfg.get("pace_loud_days", 5))
    whole_days = pace_days_signed(snap)
    disc_raw = getattr(snap, "discretionary_days_off_pace", None)
    loud_days = _round_half_away(float(disc_raw)) if disc_raw is not None else whole_days
    if whole_days >= 1 and loud_days >= loud_n:
        # 5+ days ahead. Emergency, including further txns while still there.
        first_breach = prev_risk != "breach"
        rest = list(ids)
        extra = _batch_line(len(ids), still_over=True) if ids else ""
        if first_breach:
            out.append(
                AlertEvent(
                    kind="hardcap_breach",
                    subject=pace_subject(snap),
                    body=pace_body(snap, merchants=_merchants_for(ids))
                    + extra,
                    key=f"hardcap_breach|{period}",
                    payload={
                        **snap.to_dict(),
                        "push_priority": breach_pri,
                        "interrupt": True,
                        "txn_ids": ids,
                        "also_mark_keys": [f"hardcap_over|{period}|{tid}" for tid in ids],
                    },
                )
            )
            return out
        if rest:
            key, extra_payload = _id_key(f"hardcap_over|{period}", rest)
            out.append(
                AlertEvent(
                    kind="hardcap_breach",
                    subject=pace_subject(snap),
                    body=pace_body(snap, merchants=_merchants_for(rest))
                    + extra,
                    key=key,
                    payload={
                        **snap.to_dict(),
                        "push_priority": breach_pri,
                        "interrupt": True,
                        "still_breached": True,
                        **extra_payload,
                    },
                )
            )
        return out

    if whole_days >= 1:
        # Ahead of calendar: interrupt; one buzz per sync (1 txn or a dump).
        merchants = _merchants_for(ids)
        if ids:
            key, extra_payload = _id_key(f"pace_firm|{period}", ids)
            out.append(
                AlertEvent(
                    kind="pace_warn",
                    subject=pace_subject(snap),
                    body=pace_body(snap, merchants=merchants),
                    key=key,
                    payload={
                        **snap.to_dict(),
                        "push_priority": firm_pri,
                        "interrupt": True,
                        "firm": True,
                        "expected_cents": int(expected),
                        "merchants": merchants,
                        **extra_payload,
                    },
                )
            )
        else:
            out.append(
                AlertEvent(
                    kind="pace_warn",
                    subject=pace_subject(snap),
                    body=pace_body(snap, merchants=merchants),
                    key=f"pace_firm|{period}",
                    payload={
                        **snap.to_dict(),
                        "push_priority": firm_pri,
                        "interrupt": True,
                        "firm": True,
                        "expected_cents": int(expected),
                    },
                )
            )
        return out

    return out


def make_digest(
    snap: BudgetSnapshot,
    new_txns: list[Transaction],
    flags: list[AlertEvent],
) -> AlertEvent:
    period = snap.period_start.strftime("%Y-%m")
    return AlertEvent(
        kind="digest",
        subject=digest_subject(snap),
        body=digest_body(snap, new_txns, flags),
        key=f"digest|{period}|{snap.as_of.isoformat()}",
        payload=snap.to_dict(),
    )

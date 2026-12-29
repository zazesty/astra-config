"""Inline Photon asks and small-drift auto-updates for reserves.

Follows the same band as bills (larger of $10 or 10%):
  - Drift <= $1: no-op.
  - Drift > $1 and within max($10, 10%): silent auto-update of `monthly_cents`.
  - Drift past max($10, 10%): inline Photon y/n ask (90d snooze on `n`).

Supported per-reserve `auto_ask` modes:
  - `dampened_ttm` (default when omitted): 30% blend toward trailing 12m
    monthly average, capped at ±25% per step.
  - `schedule_or_ttm`: max(scheduled cash_only bills monthly, trailing 12m monthly)
  - `tax_year`: latest tax-year-tagged total / 12, paired with a Photon y/n
    ask whenever an untagged tax payment posts.
  - `manual` / `false`: opt out.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import load_config, save_config, state_dir
from .models import AlertEvent, Transaction
from .rules import (
    bill_interval_months,
    counts_as_spend,
    parse_ym,
    parse_ymd,
    reserve_matches_txn,
    reserve_soft_matches_txn,
)

SNOOZE_DAYS = 90
MIN_SILENT_DIFF_CENTS = 100
SILENT_FLOOR_CENTS = 1000
SILENT_PCT = 0.10
DAMPEN_BLEND = 0.30
DAMPEN_MAX_STEP_RATIO = 0.25


def reserve_asks_path() -> Path:
    return state_dir() / "reserve_asks.json"


def _now_utc(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_iso(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _load_state() -> dict[str, Any]:
    path = reserve_asks_path()
    if not path.is_file():
        return {"snoozed": {}, "rejected_matches": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"snoozed": {}, "rejected_matches": {}}
    if not isinstance(data, dict):
        return {"snoozed": {}, "rejected_matches": {}}
    snoozed = data.get("snoozed")
    rejected = data.get("rejected_matches")
    return {
        "snoozed": dict(snoozed) if isinstance(snoozed, dict) else {},
        "rejected_matches": dict(rejected) if isinstance(rejected, dict) else {},
    }


def _save_state(doc: dict[str, Any]) -> None:
    path = reserve_asks_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    tmp.replace(path)


def is_reserve_snoozed(reserve_id: str, *, now: datetime | None = None) -> bool:
    doc = _load_state()
    until = _parse_iso(doc.get("snoozed", {}).get(str(reserve_id)))
    return bool(until and _now_utc(now) < until)


def snooze_reserve_adjust(
    reserve_id: str,
    *,
    days: int = SNOOZE_DAYS,
    now: datetime | None = None,
) -> dict[str, Any]:
    cur = _now_utc(now)
    until = cur + timedelta(days=max(1, int(days)))
    doc = _load_state()
    doc.setdefault("snoozed", {})[str(reserve_id)] = _iso(until)
    _save_state(doc)
    return {"ok": True, "reserve_id": str(reserve_id), "snoozed_until": _iso(until)}


def apply_reserve_adjust(reserve_id: str, new_monthly_cents: int) -> dict[str, Any]:
    new_val = int(new_monthly_cents)
    if new_val <= 0:
        return {"ok": False, "error": "invalid_amount"}
    cfg = load_config()
    for r in cfg.get("reserves") or []:
        if str(r.get("id") or "") == str(reserve_id):
            old_val = int(r.get("monthly_cents") or 0)
            r["monthly_cents"] = new_val
            save_config(cfg)
            return {
                "ok": True,
                "reserve_id": str(reserve_id),
                "name": str(r.get("name") or reserve_id),
                "old_cents": old_val,
                "new_cents": new_val,
            }
    return {"ok": False, "error": "reserve_not_found"}


def apply_reserve_match_answer(
    reserve_id: str,
    txn_id: str,
    *,
    accepted: bool,
) -> dict[str, Any]:
    """Persist a Photon y/n ruling for a soft-matched reserve charge."""
    rid = str(reserve_id)
    tid = str(txn_id)
    if accepted:
        cfg = load_config()
        for r in cfg.get("reserves") or []:
            if str(r.get("id") or "") == rid:
                confirmed = [str(x) for x in (r.get("confirmed_txn_ids") or [])]
                if tid not in confirmed:
                    confirmed.append(tid)
                r["confirmed_txn_ids"] = confirmed
                save_config(cfg)
                return {
                    "ok": True,
                    "reserve_id": rid,
                    "name": str(r.get("name") or rid),
                    "txn_id": tid,
                    "accepted": True,
                }
        return {"ok": False, "error": "reserve_not_found"}

    doc = _load_state()
    rejected_map = doc.setdefault("rejected_matches", {})
    lst = [str(x) for x in (rejected_map.get(rid) or [])]
    if tid not in lst:
        lst.append(tid)
    rejected_map[rid] = lst
    _save_state(doc)
    return {"ok": True, "reserve_id": rid, "txn_id": tid, "accepted": False}


def detect_reserve_match_asks(
    cfg: dict[str, Any],
    txns: list[Transaction] | None,
    *,
    as_of: date,
) -> list[dict[str, Any]]:
    """Find soft-matched reserve charges awaiting Photon y/n confirmation."""
    rejected_map = _load_state().get("rejected_matches") or {}
    exclude_pending = bool(cfg.get("exclude_pending", True))
    asks: list[dict[str, Any]] = []
    for r in cfg.get("reserves") or []:
        if not str(r.get("soft_match") or "").strip():
            continue
        rid = str(r.get("id") or "").strip()
        if not rid:
            continue
        ym = parse_ym(r.get("start_month"))
        start_d = date(ym[0], ym[1], 1) if ym else date(as_of.year, as_of.month, 1)
        raw_nb = r.get("not_before")
        if raw_nb:
            try:
                nb_d = parse_ymd(str(raw_nb))
                if nb_d > start_d:
                    start_d = nb_d
            except ValueError:
                pass
        rejected = {str(x) for x in (rejected_map.get(rid) or [])}
        rname = str(r.get("name") or rid)
        for t in txns or []:
            if not counts_as_spend(t, exclude_pending=exclude_pending):
                continue
            if int(t.amount_cents) <= 0:
                continue
            d = parse_ymd(t.date)
            if not (start_d <= d <= as_of):
                continue
            if reserve_matches_txn(r, t) or str(t.id) in rejected:
                continue
            if not reserve_soft_matches_txn(r, t):
                continue
            merchant = str(getattr(t, "merchant_name", None) or t.name or "Unknown")
            asks.append(
                {
                    "key": f"reserve_match_ask|{rid}|{t.id}",
                    "reserve_id": rid,
                    "reserve_name": rname,
                    "txn_id": str(t.id),
                    "date": d.isoformat(),
                    "amount_cents": int(t.amount_cents),
                    "merchant": merchant,
                }
            )
    return asks


def apply_tax_year_answer(
    txn_id: str,
    tax_year: int,
    *,
    date_str: str = "",
    amount_cents: int = 0,
    institution: str = "",
) -> dict[str, Any]:
    """Write a tax-year ruling into accounting/tax-classifications.json."""
    path = state_dir() / "accounting" / "tax-classifications.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return {"ok": False, "error": f"unreadable tax file: {exc}"}
    else:
        doc = {"version": 1, "items": []}
    if not isinstance(doc, dict) or not isinstance(doc.get("items"), list):
        return {"ok": False, "error": "malformed tax file"}

    year_int = int(tax_year)
    items = list(doc["items"])
    updated = False
    for row in items:
        if isinstance(row, dict) and str(row.get("txn_id") or "") == str(txn_id):
            row["tax_year"] = year_int
            updated = True
            break
    if not updated:
        items.append(
            {
                "txn_id": str(txn_id),
                "date": str(date_str)[:10],
                "amount_cents": int(amount_cents),
                "institution": str(institution or ""),
                "tax_year": year_int,
                "character": "nondeductible_personal",
                "taxable": False,
                "deductible": False,
                "counts_as_income": False,
                "counts_as_spend": True,
                "source": "photon-tax-year",
                "note": f"Tax payment tagged to tax year {year_int} via Photon.",
            }
        )
    doc["items"] = items
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    tmp.replace(path)
    return {"ok": True, "txn_id": str(txn_id), "tax_year": year_int}


def scheduled_monthly_for_reserve(
    reserve: dict[str, Any],
    bills: list[dict[str, Any]] | None,
) -> int:
    """Weighted monthly sum of `cash_only` bills tied to this reserve."""
    rid = str(reserve.get("id") or "").strip().lower()
    rmatch = str(reserve.get("match") or "").strip()
    total = 0.0
    for b in bills or []:
        if not isinstance(b, dict) or not b.get("cash_only"):
            continue
        b_rid = str(b.get("reserve_id") or "").strip().lower()
        b_match = str(b.get("match") or "").strip()
        if (b_rid and b_rid == rid) or (rmatch and b_match == rmatch):
            amt = int(b.get("amount_cents") or 0)
            interval = max(1, bill_interval_months(b))
            if amt > 0:
                total += amt / interval
    return int(round(total))


def ttm_monthly_for_reserve(
    reserve: dict[str, Any],
    txns: list[Transaction] | None,
    as_of: date,
    *,
    exclude_pending: bool = True,
) -> int:
    """Trailing 12-month monthly average of spend matching this reserve."""
    start = as_of - timedelta(days=365)
    total = 0
    for t in txns or []:
        if not counts_as_spend(t, exclude_pending=exclude_pending):
            continue
        d = parse_ymd(t.date)
        if not (start <= d <= as_of):
            continue
        if reserve_matches_txn(reserve, t):
            total += int(t.amount_cents)
    return int(round(total / 12.0))


def _tax_year_map() -> dict[str, int]:
    """Return {txn_id: tax_year} from accounting/tax-classifications.json."""
    path = state_dir() / "accounting" / "tax-classifications.json"
    if not path.is_file():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    out: dict[str, int] = {}
    for row in doc.get("items") or []:
        if not isinstance(row, dict):
            continue
        tid = str(row.get("txn_id") or "").strip()
        ty = row.get("tax_year")
        if tid and isinstance(ty, int) and ty > 2000:
            out[tid] = ty
    return out


def detect_tax_year_asks(
    cfg: dict[str, Any],
    txns: list[Transaction] | None,
    *,
    as_of: date,
) -> list[dict[str, Any]]:
    """Find untagged tax-reserve spends on/after start_month needing a tax_year tag."""
    ty_map = _tax_year_map()
    exclude_pending = bool(cfg.get("exclude_pending", True))
    asks: list[dict[str, Any]] = []
    for r in cfg.get("reserves") or []:
        if str(r.get("auto_ask") or "").strip().lower() != "tax_year":
            continue
        ym = parse_ym(r.get("start_month"))
        start_d = date(ym[0], ym[1], 1) if ym else date(as_of.year, as_of.month, 1)
        for t in txns or []:
            if not counts_as_spend(t, exclude_pending=exclude_pending):
                continue
            if int(t.amount_cents) <= 0:
                continue
            d = parse_ymd(t.date)
            if not (start_d <= d <= as_of):
                continue
            if not reserve_matches_txn(r, t):
                continue
            if t.id in ty_map:
                continue
            default_year = d.year - 1 if d.month <= 5 else d.year
            alt_year = d.year if default_year == d.year - 1 else d.year - 1
            merchant = getattr(t, "merchant_name", None) or t.name or "IRS/FTB"
            asks.append(
                {
                    "key": f"tax_year_ask|{t.id}",
                    "txn_id": t.id,
                    "date": d.isoformat(),
                    "amount_cents": int(t.amount_cents),
                    "institution": str(getattr(t, "institution", "") or ""),
                    "merchant": str(merchant),
                    "reserve_id": str(r.get("id") or "taxes"),
                    "reserve_name": str(r.get("name") or "Taxes"),
                    "default_year": default_year,
                    "alt_year": alt_year,
                }
            )
    return asks


def dampened_target_cents(current_cents: int, actual_cents: int) -> int:
    """Move 30% of the way from current toward actual, capped at ±25% per step."""
    cur = max(0, int(current_cents))
    act = max(0, int(actual_cents))
    if cur <= 0:
        return act
    blended = int(round(cur + DAMPEN_BLEND * (act - cur)))
    max_step = int(round(cur * DAMPEN_MAX_STEP_RATIO))
    lo = max(1, cur - max_step)
    hi = cur + max_step
    return max(lo, min(hi, blended))


def detect_reserve_updates_and_asks(
    cfg: dict[str, Any],
    txns: list[Transaction] | None,
    *,
    as_of: date,
    now: datetime | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Split reserve drifts into silent small updates (<= max($10, 10%)) and Photon asks."""
    ty_map = _tax_year_map()
    exclude_pending = bool(cfg.get("exclude_pending", True))
    quarter = (as_of.month - 1) // 3 + 1
    updates: list[dict[str, Any]] = []
    asks: list[dict[str, Any]] = []

    for r in cfg.get("reserves") or []:
        if int(r.get("rolling_avg_months") or 0) > 0 or r.get("carryover") is False:
            continue
        raw_mode = r.get("auto_ask")
        if raw_mode is False:
            continue
        mode = str(raw_mode if raw_mode is not None else "dampened_ttm").strip().lower()
        rid = str(r.get("id") or "").strip()
        if not rid or mode in ("manual", "off", "none", "false"):
            continue
        if is_reserve_snoozed(rid, now=now):
            continue
        current = int(r.get("monthly_cents") or 0)
        name = str(r.get("name") or rid)
        target = 0
        basis = ""

        if mode == "dampened_ttm":
            ttm = ttm_monthly_for_reserve(r, txns, as_of, exclude_pending=exclude_pending)
            if ttm <= 0:
                continue
            target = dampened_target_cents(current, ttm)
            basis = f"30% blend toward trailing 12m (${ttm / 100:.2f}/mo)"
        elif mode == "schedule_or_ttm":
            sched = scheduled_monthly_for_reserve(r, cfg.get("bills"))
            ttm = ttm_monthly_for_reserve(r, txns, as_of, exclude_pending=exclude_pending)
            target = max(sched, ttm)
            basis = "scheduled deliveries" if sched >= ttm else "trailing 12m"
        elif mode == "tax_year":
            by_year: dict[int, int] = {}
            for t in txns or []:
                if not counts_as_spend(t, exclude_pending=exclude_pending):
                    continue
                if int(t.amount_cents) <= 0:
                    continue
                if not reserve_matches_txn(r, t):
                    continue
                ty = ty_map.get(t.id)
                if not ty:
                    continue
                by_year[ty] = by_year.get(ty, 0) + int(t.amount_cents)
            if not by_year:
                continue
            latest_year = max(by_year.keys())
            yr_total = by_year[latest_year]
            target = int(round(yr_total / 12.0))
            basis = f"tax year {latest_year} (${yr_total / 100:.2f}/yr)"
        else:
            continue

        if target <= 0:
            continue
        diff = abs(target - current)
        if diff <= MIN_SILENT_DIFF_CENTS:
            continue
        slack = max(SILENT_FLOOR_CENTS, int(round(current * SILENT_PCT)))
        row = {
            "key": f"reserve_adjust|{rid}|{as_of.year}Q{quarter}",
            "reserve_id": rid,
            "name": name,
            "old_cents": current,
            "new_cents": target,
            "basis": basis,
            "mode": mode,
        }
        if current > 0 and diff <= slack:
            updates.append(row)
        else:
            asks.append(row)
    return {"updates": updates, "asks": asks}


def detect_reserve_adjust_asks(
    cfg: dict[str, Any],
    txns: list[Transaction] | None,
    *,
    as_of: date,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Propose Photon y/n reserve adjustments for drifts above max($10, 10%)."""
    return detect_reserve_updates_and_asks(cfg, txns, as_of=as_of, now=now)["asks"]


def notify_reserve_asks(
    cfg: dict[str, Any],
    txns: list[Transaction] | None,
    *,
    as_of: date,
    dry_run: bool = True,
) -> list[dict[str, Any]]:
    """Apply small silent reserve updates and send at most ONE inline Photon y/n prompt.

    Never sends numbered asks and never stacks multiple pending prompts: if any
    Photon ask is already pending, waits until it is answered before sending the next.
    """
    from .notify import send_alert
    from .photon_asks import enqueue_photon_ask, list_pending_photon_asks
    from .store import already_notified

    split = detect_reserve_updates_and_asks(cfg, txns, as_of=as_of)
    if not dry_run:
        for upd in split["updates"]:
            apply_reserve_adjust(upd["reserve_id"], upd["new_cents"])
            snooze_reserve_adjust(upd["reserve_id"])
            for r in cfg.get("reserves") or []:
                if str(r.get("id") or "") == upd["reserve_id"]:
                    r["monthly_cents"] = upd["new_cents"]

    # One ask at a time: if anything is already awaiting a Photon reply, wait.
    if not dry_run and list_pending_photon_asks():
        return []

    tax_asks = [
        a for a in detect_tax_year_asks(cfg, txns, as_of=as_of)
        if not already_notified(a["key"])
    ]
    if tax_asks:
        ask = tax_asks[0]
        key = ask["key"]
        summary = (
            f"{ask['merchant']} ${ask['amount_cents'] / 100:.2f} on {ask['date']} "
            f"— tax year {ask['default_year']}? (y={ask['default_year']}, n={ask['alt_year']})"
        )
        if not dry_run:
            enqueue_photon_ask(
                kind="tax_year_ask",
                key=key,
                item_id=ask["txn_id"],
                name=ask["merchant"],
                summary=summary,
                meta={
                    "txn_id": ask["txn_id"],
                    "date": ask["date"],
                    "amount_cents": ask["amount_cents"],
                    "institution": ask["institution"],
                    "default_year": ask["default_year"],
                    "alt_year": ask["alt_year"],
                },
            )
        body = (
            f"Tax year: {ask['merchant']} ${ask['amount_cents'] / 100:.2f} "
            f"on {ask['date']} — is this for {ask['default_year']}? "
            f"Reply y ({ask['default_year']}) or n ({ask['alt_year']}).\n"
        )
        ev = AlertEvent(
            kind="tax_year_ask",
            subject=f"Budget Bot: tax year — {ask['merchant']}",
            body=body,
            key=key,
            payload={"txn_id": ask["txn_id"]},
        )
        status = send_alert(ev, dry_run=dry_run, channel="photon")
        return [{"kind": "tax_year_ask", "key": key, "status": status, "subject": ev.subject}]

    match_asks = [
        a for a in detect_reserve_match_asks(cfg, txns, as_of=as_of)
        if not already_notified(a["key"])
    ]
    if match_asks:
        ask = match_asks[0]
        key = ask["key"]
        summary = (
            f"{ask['merchant']} ${ask['amount_cents'] / 100:.2f} on {ask['date']} "
            f"— count toward {ask['reserve_name']} reserve? (y/n)"
        )
        if not dry_run:
            enqueue_photon_ask(
                kind="reserve_match_ask",
                key=key,
                item_id=ask["reserve_id"],
                name=ask["reserve_name"],
                summary=summary,
                meta={
                    "reserve_id": ask["reserve_id"],
                    "txn_id": ask["txn_id"],
                    "date": ask["date"],
                    "amount_cents": ask["amount_cents"],
                    "merchant": ask["merchant"],
                },
            )
        body = (
            f"Reserve match: {ask['merchant']} ${ask['amount_cents'] / 100:.2f} "
            f"on {ask['date']} — count toward {ask['reserve_name']} reserve? "
            f"Reply y or n.\n"
        )
        ev = AlertEvent(
            kind="reserve_match_ask",
            subject=f"Budget Bot: reserve match — {ask['merchant']}",
            body=body,
            key=key,
            payload={"reserve_id": ask["reserve_id"], "txn_id": ask["txn_id"]},
        )
        status = send_alert(ev, dry_run=dry_run, channel="photon")
        return [{"kind": "reserve_match_ask", "key": key, "status": status, "subject": ev.subject}]

    adj_asks = [
        a for a in split["asks"]
        if not already_notified(a["key"])
    ]
    if adj_asks:
        ask = adj_asks[0]
        key = ask["key"]
        summary = (
            f"{ask['name']} reserve: ${ask['old_cents'] / 100:.2f} -> "
            f"${ask['new_cents'] / 100:.2f}/mo ({ask['basis']})"
        )
        if not dry_run:
            enqueue_photon_ask(
                kind="reserve_adjust",
                key=key,
                item_id=ask["reserve_id"],
                name=ask["name"],
                summary=summary,
                meta={
                    "reserve_id": ask["reserve_id"],
                    "old_cents": ask["old_cents"],
                    "new_cents": ask["new_cents"],
                    "basis": ask["basis"],
                },
            )
        body = (
            f"Reserve check: {ask['name']} is ${ask['old_cents'] / 100:.2f}/mo; "
            f"{ask['basis']} is ${ask['new_cents'] / 100:.2f}/mo. "
            f"Update to ${ask['new_cents'] / 100:.2f}/mo? Reply y or n.\n"
        )
        ev = AlertEvent(
            kind="reserve_adjust",
            subject=f"Budget Bot: reserve check — {ask['name']}",
            body=body,
            key=key,
            payload={"reserve_id": ask["reserve_id"]},
        )
        status = send_alert(ev, dry_run=dry_run, channel="photon")
        return [{"kind": "reserve_adjust", "key": key, "status": status, "subject": ev.subject}]

    return []

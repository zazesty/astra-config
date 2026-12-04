"""Drop leftover-funded buy-queue rows on a high-conf named charge.

A named merchant auto-clears when the amount is in band. No merchant
matches on amount only and asks; it never auto-clears. Never matches
opaque MasterMoney / bare POS, pending, or transfers. One charge claims
one row. A named match wins over an amount-only ask.
"""

from __future__ import annotations

import fcntl
import json
import re
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .config import save_config, state_dir
from .models import Transaction
from .transfers import is_opaque_mastermoney

DEFAULT_TOL_PCT = 0.15
MIN_TOL_CENTS = 1000  # $10 floor so a $90 row still has room
# Warehouse and costco.com only. Gas posts as "COSTCO GAS" and must not ask.
COSTCO_MATCH = r"COSTCO WHSE|WWW\s*COSTCO|COSTCO\.COM"


def buy_queue_pulled_path():
    return state_dir() / "buy_queue_pulled.jsonl"


def buy_queue_claims_path() -> Path:
    return state_dir() / "buy_queue_claims.json"


@contextmanager
def buy_queue_lock() -> Iterator[None]:
    """Exclusive lock for read-modify-write of buy-queue state & claims."""
    path = state_dir() / "buy_queue.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def canonical_purchase_id(t: Transaction) -> str:
    """Stable purchase key across pending -> posted (and expected-tax) updates."""
    return str(t.pending_transaction_id or t.id)


def purchase_aliases(t: Transaction) -> set[str]:
    """All transaction identifiers belonging to the same canonical purchase."""
    return {x for x in (str(t.id or ""), str(t.pending_transaction_id or "")) if x}


def _lookup_pending_id(txn_id: str) -> str | None:
    """Best-effort lookup of pending_transaction_id from txns.json in state_dir."""
    if not txn_id:
        return None
    p = state_dir() / "txns.json"
    if not p.is_file():
        return None
    try:
        raw = json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, list):
        return None
    for row in raw:
        if isinstance(row, dict) and str(row.get("id") or "") == txn_id:
            ptid = row.get("pending_transaction_id")
            return str(ptid) if ptid else None
    return None


def _load_claims_unlocked() -> dict[str, Any]:
    path = buy_queue_claims_path()
    doc: dict[str, Any] = {"claims": {}, "rejected": {}}
    if path.is_file():
        try:
            raw = json.loads(path.read_text())
            if isinstance(raw, dict):
                if isinstance(raw.get("claims"), dict):
                    doc["claims"] = dict(raw["claims"])
                if isinstance(raw.get("rejected"), dict):
                    doc["rejected"] = {
                        str(k): list(v)
                        for k, v in raw["rejected"].items()
                        if isinstance(v, list)
                    }
        except (OSError, json.JSONDecodeError):
            pass
    # Seed legacy pulls from buy_queue_pulled.jsonl that have a txn_id.
    pulled_path = buy_queue_pulled_path()
    if pulled_path.is_file():
        try:
            for line in pulled_path.read_text().splitlines():
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                if not isinstance(rec, dict):
                    continue
                tid = str(rec.get("txn_id") or "").strip()
                if not tid:
                    continue
                ptid = str(rec.get("pending_transaction_id") or "").strip() or None
                canon = str(rec.get("canonical_purchase_id") or "").strip() or ptid or tid
                aliases = {x for x in (tid, ptid, canon) if x}
                if _find_claim_for_aliases(doc, aliases) is None:
                    doc["claims"][canon] = {
                        "canonical_purchase_id": canon,
                        "txn_id": tid,
                        "pending_transaction_id": ptid,
                        "aliases": sorted(aliases),
                        "row_id": str(rec.get("id") or ""),
                        "row_name": str(rec.get("name") or rec.get("id") or ""),
                        "amount_cents": int(rec.get("amount_cents") or 0),
                        "source": str(rec.get("reason") or "legacy_pull"),
                        "claimed_at": str(rec.get("pulled_at") or ""),
                    }
        except (OSError, json.JSONDecodeError):
            pass
    return doc


def load_buy_queue_claims() -> dict[str, Any]:
    return _load_claims_unlocked()


def _save_claims_unlocked(doc: dict[str, Any]) -> None:
    path = buy_queue_claims_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n")
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    tmp.replace(path)
    try:
        path.chmod(0o600)
    except OSError:
        pass


def _find_claim_for_aliases(
    claims_doc: dict[str, Any] | None, aliases: set[str]
) -> dict[str, Any] | None:
    if not claims_doc or not aliases:
        return None
    claims = claims_doc.get("claims") or {}
    for a in aliases:
        if a in claims and isinstance(claims[a], dict):
            return claims[a]
    for rec in claims.values():
        if not isinstance(rec, dict):
            continue
        rec_aliases: set[str] = {str(x) for x in (rec.get("aliases") or ()) if x}
        if rec.get("txn_id"):
            rec_aliases.add(str(rec["txn_id"]))
        if rec.get("pending_transaction_id"):
            rec_aliases.add(str(rec["pending_transaction_id"]))
        if rec.get("canonical_purchase_id"):
            rec_aliases.add(str(rec["canonical_purchase_id"]))
        if aliases & rec_aliases:
            return rec
    return None


def _is_pair_rejected(
    claims_doc: dict[str, Any] | None, row_id: str, aliases: set[str]
) -> bool:
    if not claims_doc or not row_id or not aliases:
        return False
    rej = (claims_doc.get("rejected") or {}).get(row_id) or []
    return any(a in rej for a in aliases)


def _clear_rejected_unlocked(
    claims_doc: dict[str, Any], row_id: str, aliases: set[str]
) -> None:
    rejected = claims_doc.setdefault("rejected", {})
    existing = rejected.get(row_id)
    if not existing:
        return
    kept = [x for x in existing if x not in aliases]
    if kept:
        rejected[row_id] = kept
    else:
        rejected.pop(row_id, None)


def _blob(t: Transaction) -> str:
    return f"{t.merchant_name or ''} {t.name or ''}"


def _is_named_spend(t: Transaction) -> bool:
    if t.pending or t.excluded or t.transfer:
        return False
    if (t.amount_cents or 0) <= 0:
        return False
    return not is_opaque_mastermoney(name=t.name or "", merchant_name=t.merchant_name)


def _amount_tol_cents(row: dict[str, Any]) -> int:
    if row.get("amount_tol_cents") is not None:
        return max(0, int(row["amount_tol_cents"]))
    target = int(row.get("amount_cents") or 0)
    pct = float(row.get("amount_tol_pct") or DEFAULT_TOL_PCT)
    return max(MIN_TOL_CENTS, int(round(abs(target) * pct)))


def _amount_in_band(posted: int, row: dict[str, Any]) -> bool:
    target = int(row.get("amount_cents") or 0)
    if target <= 0 or posted <= 0:
        return False
    return abs(posted - target) <= _amount_tol_cents(row)


def _on_or_after(t: Transaction, row: dict[str, Any]) -> bool:
    """Inclusive not_before (YYYY-MM-DD) skips older ledger hits.

    Enforces added-date inclusive matching: posted >= floor. Older
    transactions (posted < floor) never match.
    """
    floor = str(
        row.get("not_before") or row.get("added") or row.get("added_date") or ""
    ).strip()[:10]
    if not floor:
        return True
    posted = (t.date or "")[:10]
    return bool(posted) and posted >= floor


def is_costco_merchant(merchant: str) -> bool:
    return bool(re.search(r"\bcostco\b", merchant or "", re.I))


def needs_confirm(row: dict[str, Any]) -> bool:
    """Costco, a Notes ask, or a blank merchant asks. Other named merchants clear."""
    if bool(row.get("confirm")):
        return True
    return is_costco_merchant(str(row.get("merchant") or ""))


def _has_name_pattern(row: dict[str, Any]) -> bool:
    return bool(str(row.get("match") or "").strip())


def _amount_only_row(row: dict[str, Any]) -> bool:
    """No merchant and no regex. These ask; they never auto-clear."""
    return not _has_name_pattern(row) and not str(row.get("merchant") or "").strip()


def _row_matchable(row: dict[str, Any]) -> bool:
    if not row.get("id"):
        return False
    if row.get("display_only") or row.get("match_enabled") is False:
        return False
    if int(row.get("amount_cents") or 0) <= 0:
        return False
    if _has_name_pattern(row):
        return True
    return _amount_only_row(row) and needs_confirm(row)


def _name_match(t: Transaction, row: dict[str, Any]) -> bool:
    pat = str(row.get("match") or "").strip()
    if not pat:
        return _amount_only_row(row) and needs_confirm(row)
    try:
        return bool(re.search(pat, _blob(t), re.I))
    except re.error:
        return False


def _dollars(cents: int) -> str:
    cents = int(cents)
    sign = "-" if cents < 0 else ""
    whole, frac = divmod(abs(cents), 100)
    if frac == 0:
        return f"{sign}${whole}"
    return f"{sign}${whole}.{frac:02d}"


def _parse_iso_utc(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _load_pending_asks_unlocked(*, now: datetime | None = None) -> dict[str, set[str]]:
    """Return row_ids and purchase_aliases with an outstanding confirmation."""
    row_ids: set[str] = set()
    purchase_ids: set[str] = set()
    cur = now or datetime.now(timezone.utc)

    photon_path = state_dir() / "photon_asks.json"
    if photon_path.is_file():
        try:
            raw = json.loads(photon_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            raw = None
        if isinstance(raw, dict):
            for entry in raw.get("pending") or ():
                if not isinstance(entry, dict) or entry.get("kind") != "buy_queue_ask":
                    continue
                exp = _parse_iso_utc(entry.get("expires_at"))
                if exp is not None and exp <= cur:
                    continue
                raw_meta = entry.get("meta")
                meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
                rid = str(entry.get("item_id") or meta.get("id") or "").strip()
                if rid:
                    row_ids.add(rid)
                for key in ("txn_id", "pending_transaction_id", "canonical_purchase_id"):
                    val = str(meta.get(key) or "").strip()
                    if val:
                        purchase_ids.add(val)

    web_path = state_dir() / "buy_queue_asks.json"
    if web_path.is_file():
        try:
            raw = json.loads(web_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            raw = None
        if isinstance(raw, dict) and isinstance(raw.get("asks"), dict):
            for entry in raw["asks"].values():
                if not isinstance(entry, dict) or entry.get("answer") is not None:
                    continue
                rid = str(entry.get("id") or "").strip()
                if rid:
                    row_ids.add(rid)
                for key in ("txn_id", "pending_transaction_id", "canonical_purchase_id"):
                    val = str(entry.get(key) or "").strip()
                    if val:
                        purchase_ids.add(val)

    return {"row_ids": row_ids, "purchase_aliases": purchase_ids}


def load_buy_queue_pending_asks() -> dict[str, set[str]]:
    return _load_pending_asks_unlocked()


def _classify_claims(
    queue: list[dict[str, Any]] | None,
    txns: list[Transaction] | None,
    *,
    claims: dict[str, Any] | None = None,
) -> list[tuple[Transaction, dict[str, Any], bool]]:
    """One canonical purchase, one row.

    Named pattern beats amount-only ask, then closest $. If multiple plausible
    matches exist for either the transaction (including mixed rank) or the row,
    mark ambiguous=True so callers ask to confirm the strongest instead of auto-pulling.
    """
    rows = [r for r in (queue or []) if _row_matchable(r)]
    if not rows:
        return []
    claimed_purchases: set[str] = set()
    claimed_row: set[str] = set()
    chosen: list[tuple[Transaction, dict[str, Any], bool]] = []
    candidates: list[tuple[int, int, str, str, str, Transaction, dict[str, Any]]] = []
    row_matches: dict[str, set[str]] = defaultdict(set)
    txn_matches: dict[str, set[str]] = defaultdict(set)

    for t in txns or []:
        if not _is_named_spend(t):
            continue
        t_aliases = purchase_aliases(t)
        if claims and _find_claim_for_aliases(claims, t_aliases) is not None:
            continue
        t_canon = canonical_purchase_id(t)
        for row in rows:
            rid = str(row.get("id") or "")
            if _amount_only_row(row) and not str(row.get("not_before") or "").strip():
                continue
            if (
                not rid
                or not _on_or_after(t, row)
                or not _name_match(t, row)
                or not _amount_in_band(t.amount_cents, row)
            ):
                continue
            if claims and _is_pair_rejected(claims, rid, t_aliases):
                continue
            gap = abs(int(t.amount_cents) - int(row.get("amount_cents") or 0))
            # Named pattern first so stronger match is asked before weaker fallback.
            rank = 0 if _has_name_pattern(row) else 1
            candidates.append((rank, gap, t.date or "", t.id, rid, t, row))
            row_matches[t_canon].add(rid)
            txn_matches[rid].add(t_canon)

    candidates.sort(key=lambda x: (x[0], x[1], x[2], x[3], x[4]))
    for _rank, _gap, _d, _tid, rid, t, row in candidates:
        t_aliases = purchase_aliases(t)
        if (t_aliases & claimed_purchases) or (rid in claimed_row):
            continue
        claimed_purchases.update(t_aliases)
        claimed_row.add(rid)
        t_canon = canonical_purchase_id(t)
        ambiguous = len(row_matches[t_canon]) > 1 or len(txn_matches[rid]) > 1
        chosen.append((t, row, ambiguous))
    return chosen


def _claim_rows(
    queue: list[dict[str, Any]] | None,
    txns: list[Transaction] | None,
    *,
    claims: dict[str, Any] | None = None,
) -> list[tuple[Transaction, dict[str, Any]]]:
    """One charge, one row. A named pattern beats an amount-only ask, then closest $."""
    return [(t, row) for t, row, _ambiguous in _classify_claims(queue, txns, claims=claims)]


def proposed_buy_queue_pulls(
    queue: list[dict[str, Any]] | None,
    txns: list[Transaction] | None,
    *,
    claims: dict[str, Any] | None = None,
    pending_asks: dict[str, set[str]] | None = None,
) -> list[dict[str, Any]]:
    """High-conf unambiguous named+amount hits that auto-clear."""
    pending_rows = set((pending_asks or {}).get("row_ids") or ())
    pending_aliases = set((pending_asks or {}).get("purchase_aliases") or ())
    return [
        {
            "id": str(row.get("id") or ""),
            "name": row.get("name") or row.get("id"),
            "amount_cents": int(row.get("amount_cents") or 0),
            "txn_id": t.id,
        }
        for t, row, ambiguous in _classify_claims(queue, txns, claims=claims)
        if not needs_confirm(row)
        and not ambiguous
        and str(row.get("id") or "") not in pending_rows
        and not (purchase_aliases(t) & pending_aliases)
    ]


def proposed_buy_queue_asks(
    queue: list[dict[str, Any]] | None,
    txns: list[Transaction] | None,
    *,
    claims: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """In-band hits on confirm rows or ambiguous multi-match candidates."""
    asks = []
    for t, row, ambiguous in _classify_claims(queue, txns, claims=claims):
        if not needs_confirm(row) and not ambiguous:
            continue
        merchant = str(row.get("merchant") or "").strip()
        if not merchant:
            merchant = (t.merchant_name or t.name or "That charge").strip() or "That charge"
        listed = int(row.get("amount_cents") or 0)
        asks.append(
            {
                "id": str(row.get("id") or ""),
                "name": row.get("name") or row.get("id"),
                "amount_cents": listed,
                "txn_id": t.id,
                "pending_transaction_id": t.pending_transaction_id,
                "canonical_purchase_id": canonical_purchase_id(t),
                "txn_cents": int(t.amount_cents or 0),
                "txn_date": (t.date or "")[:10],
                "merchant": merchant,
                "ambiguous": ambiguous,
            }
        )
    return asks


def apply_buy_queue_pulls(
    queue: list[dict[str, Any]] | None,
    pulls: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    drop = {str(p.get("id") or "") for p in pulls if p.get("id")}
    if not drop:
        return list(queue or [])
    return [r for r in (queue or []) if str(r.get("id") or "") not in drop]


def replace_buy_queue(cfg: dict[str, Any], rows: list[dict[str, Any]]) -> None:
    """Write buy_queue back without reshuffling the rest of the config."""
    cfg["buy_queue"] = rows
    from .config import config_path

    path = config_path()
    if not path.exists():
        save_config(cfg)
        return
    data = json.loads(path.read_text())
    data["buy_queue"] = rows
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=True) + "\n")
    tmp.replace(path)
    try:
        path.chmod(0o600)
    except OSError:
        pass


def _reload_buy_queue_from_disk_unlocked(cfg: dict[str, Any]) -> None:
    from .config import config_path

    path = config_path()
    if not path.exists():
        return
    try:
        data = json.loads(path.read_text())
        if isinstance(data, dict) and isinstance(data.get("buy_queue"), list):
            cfg["buy_queue"] = data["buy_queue"]
    except (OSError, json.JSONDecodeError):
        pass


def _append_pulled_log_unlocked(records: list[dict[str, Any]]) -> None:
    if not records:
        return
    path = buy_queue_pulled_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        for rec in records:
            f.write(json.dumps(rec, separators=(",", ":")) + "\n")
    try:
        path.chmod(0o600)
    except OSError:
        pass


def persist_buy_queue_pulls(
    cfg: dict[str, Any],
    txns: list[Transaction] | None,
) -> list[dict[str, Any]]:
    with buy_queue_lock():
        _reload_buy_queue_from_disk_unlocked(cfg)
        claims_doc = _load_claims_unlocked()
        pending_asks = _load_pending_asks_unlocked()
        pulls = proposed_buy_queue_pulls(
            cfg.get("buy_queue"),
            txns,
            claims=claims_doc,
            pending_asks=pending_asks,
        )
        if not pulls:
            return []
        by_id = {t.id: t for t in (txns or [])}
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        committed: list[dict[str, Any]] = []
        log_records: list[dict[str, Any]] = []
        for p in pulls:
            rid = str(p.get("id") or "")
            tid = str(p.get("txn_id") or "")
            t = by_id.get(tid)
            aliases = purchase_aliases(t) if t else ({tid} if tid else set())
            canon = canonical_purchase_id(t) if t else tid
            if not canon or _find_claim_for_aliases(claims_doc, aliases) is not None:
                continue
            claims_doc["claims"][canon] = {
                "canonical_purchase_id": canon,
                "txn_id": tid,
                "pending_transaction_id": t.pending_transaction_id if t else None,
                "aliases": sorted(aliases),
                "row_id": rid,
                "row_name": str(p.get("name") or rid),
                "amount_cents": int(p.get("amount_cents") or 0),
                "txn_cents": int(t.amount_cents or 0) if t else int(p.get("amount_cents") or 0),
                "source": "auto_pull",
                "claimed_at": ts,
            }
            _clear_rejected_unlocked(claims_doc, rid, aliases)
            rec = dict(p)
            rec["canonical_purchase_id"] = canon
            if t and t.pending_transaction_id:
                rec["pending_transaction_id"] = t.pending_transaction_id
            committed.append(rec)
            log_rec = dict(rec)
            log_rec["pulled_at"] = ts
            log_records.append(log_rec)
        if not committed:
            return []
        _save_claims_unlocked(claims_doc)
        replace_buy_queue(cfg, apply_buy_queue_pulls(cfg.get("buy_queue"), committed))
        _append_pulled_log_unlocked(log_records)
        return committed


def buy_queue_ask_events(
    queue: list[dict[str, Any]] | None,
    txns: list[Transaction] | None,
    *,
    claims: dict[str, Any] | None = None,
) -> list[Any]:
    """One pri-0 question per uncertain charge. Not coalesced with pace or breach."""
    from .models import AlertEvent

    events = []
    for ask in proposed_buy_queue_asks(queue, txns, claims=claims):
        name = str(ask["name"])
        paid = _dollars(int(ask["txn_cents"]))
        listed = _dollars(int(ask["amount_cents"]))
        when = ask["txn_date"] or "that charge"
        canon = str(ask.get("canonical_purchase_id") or ask["txn_id"])
        events.append(
            AlertEvent(
                kind="buy_queue_ask",
                subject=f"{name}?",
                body=(
                    f"{ask['merchant']} {paid} on {when}. "
                    f"Listed at {listed}. Still on the list.\n"
                ),
                key=f"buyq-ask:{ask['id']}:{canon}",
                payload={
                    "push_priority": 0,
                    "txn_id": ask["txn_id"],
                    "ask": ask,
                    "open_url_title": "Yes or no",
                },
            )
        )
    return events


def notify_buy_queue_asks(
    cfg: dict[str, Any],
    txns: list[Transaction] | None,
    *,
    dry_run: bool,
) -> list[dict[str, str]]:
    from .notify import already_notified, send_alert
    from .photon_asks import enqueue_photon_ask

    with buy_queue_lock():
        _reload_buy_queue_from_disk_unlocked(cfg)
        claims_doc = _load_claims_unlocked()
        events = buy_queue_ask_events(cfg.get("buy_queue"), txns, claims=claims_doc)
        prepared: list[tuple[Any, dict[str, Any]]] = []
        for ev in events:
            ask = ev.payload.get("ask") or {}
            name = str(ask.get("name") or ev.subject.rstrip("?"))
            paid = _dollars(int(ask.get("txn_cents") or 0))
            listed = _dollars(int(ask.get("amount_cents") or 0))
            when = str(ask.get("txn_date") or "that charge")
            merchant = str(ask.get("merchant") or "Charge")
            code = "?"
            if not dry_run and not already_notified(ev.key):
                entry = enqueue_photon_ask(
                    kind="buy_queue_ask",
                    key=ev.key,
                    item_id=str(ask.get("id") or ""),
                    name=name,
                    summary=f"{name} ({merchant} {paid} on {when})",
                    meta=ask,
                )
                code = str(entry["code"])
            ev.body = (
                f'Buy list (#{code}): {merchant} {paid} on {when} '
                f'— was that "{name}" ({listed})? Reply y/n (or y {code} / n {code}).\n'
            )
            prepared.append((ev, ask))

    results = []
    for ev, _ask in prepared:
        st = send_alert(ev, dry_run=dry_run, channel="photon")
        results.append(
            {"kind": ev.kind, "key": ev.key, "status": st, "subject": ev.subject}
        )
    return results


def _drop_row_unlocked(
    cfg: dict[str, Any],
    row_id: str,
    *,
    reason: str,
    extra_log: dict[str, Any] | None = None,
) -> bool:
    _reload_buy_queue_from_disk_unlocked(cfg)
    rid = str(row_id or "").strip()
    rows = list(cfg.get("buy_queue") or [])
    kept = [r for r in rows if str(r.get("id") or "") != rid]
    if len(kept) == len(rows) or not rid:
        return False
    replace_buy_queue(cfg, kept)
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    rec: dict[str, Any] = {"id": rid, "pulled_at": ts, "reason": reason}
    if extra_log:
        for k, v in extra_log.items():
            if v is not None:
                rec[k] = v
    _append_pulled_log_unlocked([rec])
    return True


def drop_buy_queue_row(cfg: dict[str, Any], row_id: str, *, reason: str) -> bool:
    """Manual yes: remove one row and log it. Does not rewrite the Astra table."""
    with buy_queue_lock():
        return _drop_row_unlocked(cfg, row_id, reason=reason)


def confirm_buy_queue_claim(
    cfg: dict[str, Any],
    *,
    row_id: str,
    txn_id: str | None = None,
    pending_transaction_id: str | None = None,
    canonical_id: str | None = None,
    row_name: str | None = None,
    amount_cents: int = 0,
    txn_cents: int = 0,
    source: str = "manual",
    reason: str = "manual",
) -> dict[str, Any]:
    """Durably and exclusively claim a canonical purchase for row_id, then drop the row."""
    rid = str(row_id or "").strip()
    tid = str(txn_id or "").strip() or None
    ptid = str(pending_transaction_id or "").strip() or None
    if not ptid and tid:
        ptid = _lookup_pending_id(tid)
    canon = str(canonical_id or "").strip() or ptid or tid
    aliases = {x for x in (tid, ptid, canon) if x}

    with buy_queue_lock():
        _reload_buy_queue_from_disk_unlocked(cfg)
        claims_doc = _load_claims_unlocked()
        if aliases:
            existing = _find_claim_for_aliases(claims_doc, aliases)
            if existing is not None:
                existing_rid = str(existing.get("row_id") or "")
                if existing_rid and existing_rid != rid:
                    return {
                        "ok": False,
                        "conflict": True,
                        "claimed_by": existing_rid,
                        "claimed_name": str(existing.get("row_name") or existing_rid),
                        "dropped": False,
                    }
                # Idempotent re-confirm for the same row_id
                _clear_rejected_unlocked(claims_doc, rid, aliases)
                _save_claims_unlocked(claims_doc)
                dropped = _drop_row_unlocked(
                    cfg,
                    rid,
                    reason=reason,
                    extra_log={
                        "txn_id": tid,
                        "pending_transaction_id": ptid,
                        "canonical_purchase_id": canon,
                    },
                )
                return {
                    "ok": True,
                    "conflict": False,
                    "already_claimed": True,
                    "dropped": dropped,
                    "canonical_purchase_id": canon,
                }

        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if canon:
            claims_doc["claims"][canon] = {
                "canonical_purchase_id": canon,
                "txn_id": tid,
                "pending_transaction_id": ptid,
                "aliases": sorted(aliases),
                "row_id": rid,
                "row_name": str(row_name or rid),
                "amount_cents": int(amount_cents or 0),
                "txn_cents": int(txn_cents or 0),
                "source": source,
                "claimed_at": ts,
            }
            _clear_rejected_unlocked(claims_doc, rid, aliases)
            _save_claims_unlocked(claims_doc)

        dropped = _drop_row_unlocked(
            cfg,
            rid,
            reason=reason,
            extra_log={
                "txn_id": tid,
                "pending_transaction_id": ptid,
                "canonical_purchase_id": canon,
            },
        )
        return {
            "ok": True,
            "conflict": False,
            "already_claimed": False,
            "dropped": dropped,
            "canonical_purchase_id": canon,
        }


def record_buy_queue_rejection(
    *,
    row_id: str,
    txn_id: str | None = None,
    pending_transaction_id: str | None = None,
    canonical_id: str | None = None,
) -> None:
    """Record that a canonical purchase was explicitly rejected ('no') for row_id."""
    rid = str(row_id or "").strip()
    tid = str(txn_id or "").strip() or None
    ptid = str(pending_transaction_id or "").strip() or None
    if not ptid and tid:
        ptid = _lookup_pending_id(tid)
    canon = str(canonical_id or "").strip() or ptid or tid
    aliases = {x for x in (tid, ptid, canon) if x}
    if not rid or not aliases:
        return
    with buy_queue_lock():
        claims_doc = _load_claims_unlocked()
        rejected = claims_doc.setdefault("rejected", {})
        cur = list(rejected.get(rid) or [])
        for a in sorted(aliases):
            if a not in cur:
                cur.append(a)
        rejected[rid] = cur
        _save_claims_unlocked(claims_doc)

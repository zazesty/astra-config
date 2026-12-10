"""Keep the Astra buy-queue table and config.buy_queue on the same rows.

The table in /root/memory/budget-bot-buy-queue.md is the list a chat edit
touches. config.buy_queue is what the matcher runs. Each Budget Bot pass
copies whichever side changed onto the other. A pulled row leaves the table.
An added or repriced table row lands in config. A blank merchant matches
on amount and asks; it does not auto-clear. Costco asks instead of
auto-clearing. A Notes word `ask` does the same for that named row.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import warnings
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .buy_queue import COSTCO_MATCH, is_costco_merchant, replace_buy_queue
from .config import state_dir

QUEUE_FACT = Path("/root/memory/budget-bot-buy-queue.md")
BUDGET_FACT = Path("/root/memory/budget-bot.md")
PT = ZoneInfo("America/Los_Angeles")

# Display names that must keep their existing config ids.
_ALIASES = {
    "maro toe socks 6pk": "maro-toe-socks",
    "rice cooker": "rice-cooker",
    "beard trimmer (gift, papa)": "norelco-bt7670",
    "us mobile annual": "us-mobile-annual",
    "supergrok annual": "supergrok-annual",
    "lenovo x1 carbon gen 9": "x1-carbon-g9",
    "iphone 16 pro": "iphone-16-pro",
}


def _sync_path() -> Path:
    return state_dir() / "buy_queue_sync.json"


def _fp(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _norm_merchant(merchant: str) -> str:
    return re.sub(r"\s+", " ", (merchant or "").strip().lower())


def _slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return (slug or "item")[:48]


def _parse_dollars(text: str) -> int | None:
    cleaned = text.replace("$", "").replace(",", "").replace("~", "").strip()
    if not cleaned:
        return None
    try:
        return int(round(float(cleaned) * 100))
    except ValueError:
        return None


def _split_table_line(line: str) -> list[str]:
    return [part.strip() for part in line.strip().strip("|").split("|")]


def _is_queue_header(cells: list[str]) -> bool:
    """Rank (legacy) or Pri (A/B/C bands). Both are the order-now table."""
    if not cells:
        return False
    head = cells[0].lower()
    return head in {"rank", "pri"} and any(c.lower().startswith("item") for c in cells)


def _find_queue_table(lines: list[str]) -> int | None:
    for i, line in enumerate(lines):
        cells = _split_table_line(line) if line.strip().startswith("|") else []
        if _is_queue_header(cells):
            return i
    return None


_BAND = {"a": 0, "b": 1, "c": 2}


def _table_order_key(pri: str, amount: int, name: str) -> tuple:
    """A → B → C, then lowest price. Numeric Rank stays in its own order."""
    label = (pri or "").strip().lower()
    if label in _BAND:
        return (0, _BAND[label], amount, name)
    if label.isdigit():
        return (1, int(label), amount, name)
    return (2, 0, amount, name)


def parse_queue_table(text: str, *, strict: bool = False) -> list[dict[str, Any]] | None:
    """Rows from the Order-now table. None when the table is missing or empty."""
    lines = text.splitlines()
    start = _find_queue_table(lines)
    if start is None or start + 2 >= len(lines):
        return None
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for line in lines[start + 2 :]:
        if not line.strip().startswith("|"):
            break
        cells = _split_table_line(line)
        if len(cells) < 5:
            continue
        pri, name, price, merchant, *rest = cells
        if not name or name.lower() == "item":
            continue
        cents = _parse_dollars(price)
        if cents is None or cents <= 0:
            msg = f"Buy-queue row {name!r} is missing a positive price (got {price!r}; FMV required)"
            if strict:
                raise ValueError(msg)
            warnings.warn(msg, UserWarning, stacklevel=2)
            continue
        notes = " | ".join(rest).strip()
        ask = bool(re.search(r"\bask\b", notes, re.I))
        display_only = bool(re.search(r"\b(?:display[- ]only|no[- ]match)\b", notes, re.I))
        id_match = re.search(r"\bid:([a-z0-9-]+)", notes, re.I)
        if id_match:
            rid = id_match.group(1).lower()
        else:
            rid = _ALIASES.get(name.lower(), _slug(name))
        if rid in seen:
            continue
        seen.add(rid)
        added_m = re.search(r"\badded\s+(\d{4}-\d{2}-\d{2})\b", notes, re.I)
        nb_m = re.search(r"\bnot[_-]before[:\s]+(\d{4}-\d{2}-\d{2})\b", notes, re.I)
        not_before = nb_m.group(1) if nb_m else (added_m.group(1) if added_m else None)
        rows.append(
            {
                "id": rid,
                "name": name,
                "amount_cents": cents,
                "merchant": merchant,
                "notes": notes,
                "pri": pri.strip(),
                "ask": ask,
                "display_only": display_only,
                "not_before": not_before,
            }
        )
    return rows or None


def _table_fp(rows: list[dict[str, Any]]) -> str:
    return _fp(
        [
            {
                "id": r["id"],
                "name": r["name"],
                "amount_cents": r["amount_cents"],
                "merchant": _norm_merchant(r.get("merchant") or ""),
                "ask": bool(r.get("ask")),
                "not_before": str(r.get("not_before") or ""),
            }
            for r in sorted(rows, key=lambda r: r["id"])
        ]
    )


def _config_fp(rows: list[dict[str, Any]]) -> str:
    return _fp(
        [
            {
                "id": str(r.get("id") or ""),
                "name": r.get("name") or "",
                "amount_cents": int(r.get("amount_cents") or 0),
                "merchant": _norm_merchant(str(r.get("merchant") or "")),
                "match": str(r.get("match") or ""),
                "confirm": bool(r.get("confirm")),
                "not_before": str(r.get("not_before") or ""),
            }
            for r in rows
            if r.get("id")
        ]
    )


def _today_pt() -> str:
    return datetime.now(PT).date().isoformat()


def _rows_unarmed(rows: list[dict[str, Any]]) -> bool:
    """Any row missing not_before needs a stamp."""
    for row in rows:
        if not row.get("id"):
            continue
        if not str(row.get("not_before") or "").strip():
            return True
        if not str(row.get("merchant") or "").strip() and not row.get("confirm"):
            return True
    return False


_blank_rows_unarmed = _rows_unarmed


def _spec_asks(spec: dict[str, Any]) -> bool:
    """The Notes word ``ask`` opts that named row into the Yes/No page."""
    if spec.get("ask") is True:
        return True
    return bool(re.search(r"\bask\b", str(spec.get("notes") or ""), re.I))


def _legacy_match_for_merchant(merchant: str) -> str:
    parts = [p.strip() for p in re.split(r"\s*/\s*|\s+or\s+", merchant) if p.strip()]
    if not parts:
        return ""
    return "|".join(re.escape(p) for p in parts)


def _match_for_merchant(merchant: str) -> str:
    parts = [p.strip() for p in re.split(r"\s*/\s*|\s+or\s+", merchant) if p.strip()]
    if not parts:
        return ""
    out: list[str] = []
    for p in parts:
        words = [w for w in re.split(r"[\s\-]+", p) if w]
        if words:
            out.append(r"[\s\-]*".join(re.escape(w) for w in words))
    return "|".join(out)


def _has_legacy_match(rows: list[dict[str, Any]]) -> bool:
    """Any non-Costco row still carrying an old re.escape() space-only match regex."""
    for row in rows:
        merchant = str(row.get("merchant") or "").strip()
        if not merchant or is_costco_merchant(merchant):
            continue
        legacy = _legacy_match_for_merchant(merchant)
        modern = _match_for_merchant(merchant)
        if legacy and legacy != modern and row.get("match") == legacy:
            return True
    return False


def _row_from_spec(spec: dict[str, Any], prev: dict[str, Any] | None) -> dict[str, Any]:
    merchant = str(spec.get("merchant") or "").strip()
    costco = is_costco_merchant(merchant)
    prev_merchant = _norm_merchant(str((prev or {}).get("merchant") or ""))
    # No stored merchant yet means the row predates this field. Keep its regex.
    same_merchant = prev is not None and (
        not prev_merchant or prev_merchant == _norm_merchant(merchant)
    )
    spec_nb = spec.get("not_before")
    prev_nb = (prev or {}).get("not_before") if (prev and same_merchant) else None
    not_before = str(spec_nb or prev_nb or _today_pt())

    if prev and same_merchant:
        row = dict(prev)
        row["name"] = spec["name"]
        row["amount_cents"] = int(spec["amount_cents"])
        row["merchant"] = merchant
        row["not_before"] = not_before
        if not costco and merchant and row.get("match") == _legacy_match_for_merchant(merchant):
            row["match"] = _match_for_merchant(merchant)
        if spec.get("display_only"):
            row["display_only"] = True
        else:
            row.pop("display_only", None)
        if not merchant:
            row["match"] = ""
            row["confirm"] = True
        elif costco or _spec_asks(spec):
            row["confirm"] = True
            if costco:
                row["match"] = prev.get("match") or COSTCO_MATCH
        else:
            row["confirm"] = False
        return row
    row = {
        "amount_cents": int(spec["amount_cents"]),
        "id": spec["id"],
        "match": "" if not merchant else (COSTCO_MATCH if costco else _match_for_merchant(merchant)),
        "merchant": merchant,
        "name": spec["name"],
        "not_before": not_before,
    }
    if spec.get("display_only"):
        row["display_only"] = True
    if not merchant or costco or _spec_asks(spec):
        row["confirm"] = True
    else:
        row["confirm"] = False
    return row


def _apply_specs(
    specs: list[dict[str, Any]],
    current: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    old = {str(r.get("id") or ""): r for r in current if r.get("id")}
    ordered = sorted(specs, key=lambda s: (int(s["amount_cents"]), str(s["name"]).lower()))
    return [_row_from_spec(spec, old.get(spec["id"])) for spec in ordered]


def _same_identity(specs: list[dict[str, Any]], current: list[dict[str, Any]]) -> bool:
    spec_ids = {(s["id"], int(s["amount_cents"])) for s in specs}
    cfg_ids = {
        (str(r.get("id") or ""), int(r.get("amount_cents") or 0))
        for r in current
        if r.get("id")
    }
    return spec_ids == cfg_ids


def _stamp_from_table(
    specs: list[dict[str, Any]],
    current: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """First pass: record merchant, ask flag, and not_before floor without renaming anything."""
    by_id = {s["id"]: s for s in specs}
    stamped = []
    for row in current:
        rid = str(row.get("id") or "")
        spec = by_id.get(rid)
        if not spec:
            stamped.append(row)
            continue
        nxt = dict(row)
        merchant = str(spec.get("merchant") or "").strip()
        nxt["merchant"] = merchant
        if spec.get("display_only"):
            nxt["display_only"] = True
        else:
            nxt.pop("display_only", None)
        costco = is_costco_merchant(merchant)
        asks = costco or _spec_asks(spec)
        if not merchant:
            nxt["match"] = ""
            nxt["confirm"] = True
        elif asks:
            nxt["confirm"] = True
            if costco:
                nxt["match"] = nxt.get("match") or COSTCO_MATCH
        else:
            nxt["confirm"] = False
        if not costco and merchant and nxt.get("match") == _legacy_match_for_merchant(merchant):
            nxt["match"] = _match_for_merchant(merchant)

        spec_nb = spec.get("not_before")
        if spec_nb:
            nxt["not_before"] = spec_nb
        elif not nxt.get("not_before"):
            nxt["not_before"] = _today_pt()

        stamped.append(nxt)
    return stamped


def _load_state() -> dict[str, Any]:
    path = _sync_path()
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def _save_state(table_fp: str, config_fp: str) -> None:
    path = _sync_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "table_fp": table_fp,
                "config_fp": config_fp,
                "synced_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
            indent=2,
        )
        + "\n"
    )
    try:
        path.chmod(0o600)
    except OSError:
        pass


def _seeded_line(rows: list[dict[str, Any]]) -> str:
    parts = []
    ordered = sorted(rows, key=lambda r: (int(r.get("amount_cents") or 0), str(r.get("name") or "")))
    for row in ordered:
        dollars = int(row.get("amount_cents") or 0) // 100
        merchant = str(row.get("merchant") or "").strip()
        label = str(row.get("name") or row.get("id"))
        if not merchant:
            parts.append(f"{label} ${dollars} (amount ask)")
            continue
        suffix = " (ask)" if is_costco_merchant(merchant) or row.get("confirm") else ""
        parts.append(f"{label} ${dollars} @ {merchant}{suffix}")
    body = "; ".join(parts) if parts else "(empty)"
    return f"**Seeded matcher rows (box config, reconciled each pass):** {body}."


def _bump_frontmatter(text: str) -> str:
    match = re.match(r"---\n(.*?)\n---\n", text, re.S)
    if not match:
        return text
    block = match.group(1)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

    def _ver(m: re.Match[str]) -> str:
        return f"version: {int(m.group(1)) + 1}"

    block2, n = re.subn(r"^version:\s*(\d+)\s*$", _ver, block, count=1, flags=re.M)
    if n == 0:
        block2 = block + f"\nversion: 1"
    block2, n = re.subn(r"^updated:\s*.*$", f"updated: {now}", block2, count=1, flags=re.M)
    if n == 0:
        block2 += f"\nupdated: {now}"
    return f"---\n{block2}\n---\n" + text[match.end() :]


def _render_table(text: str, specs_by_id: dict[str, dict[str, Any]], cfg_rows: list[dict[str, Any]]) -> str | None:
    lines = text.splitlines()
    start = _find_queue_table(lines)
    if start is None:
        return None
    end = start + 2
    while end < len(lines) and lines[end].strip().startswith("|"):
        end += 1
    decorated = []
    for n, row in enumerate(cfg_rows, start=1):
        rid = str(row.get("id") or "")
        spec = specs_by_id.get(rid) or {}
        pri = str(spec.get("pri") or row.get("pri") or "").strip() or str(n)
        amount = int(row.get("amount_cents") or 0)
        name = str(spec.get("name") or row.get("name") or rid)
        decorated.append((_table_order_key(pri, amount, name.lower()), pri, row, spec, name))
    decorated.sort(key=lambda item: item[0])
    rendered = []
    for _key, pri, row, spec, name in decorated:
        rid = str(row.get("id") or "")
        merchant = str(row.get("merchant") if row.get("merchant") is not None else spec.get("merchant") or "")
        notes = str(spec.get("notes") or f"id:{rid}")
        if not re.search(rf"\bid:{re.escape(rid)}\b", notes, re.I):
            notes = f"id:{rid}. {notes}".strip()
        dollars = int(row.get("amount_cents") or 0) / 100
        price = str(int(dollars)) if dollars == int(dollars) else f"{dollars:.2f}"
        rendered.append(f"| {pri} | {name} | {price} | {merchant} | {notes} |")
    new_lines = lines[: start + 2] + rendered + lines[end:]
    return "\n".join(new_lines) + ("\n" if text.endswith("\n") else "")


def _replace_seeded(text: str, line: str) -> str:
    out, n = re.subn(
        r"^\*\*Seeded matcher rows.*$",
        line,
        text,
        count=1,
        flags=re.M,
    )
    return out if n else text


def _write_fact(path: Path, text: str) -> None:
    path.write_text(text if text.endswith("\n") else text + "\n")


def _regen_indexes(memory_dir: Path) -> None:
    script = (
        "import { regenerateIndexes } from './build/memory.js'; "
        f"await regenerateIndexes({json.dumps(str(memory_dir))});"
    )
    subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd="/root/grok-mcp",
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )


def reconcile_buy_queue(
    cfg: dict[str, Any],
    *,
    queue_fact: Path | None = None,
    budget_fact: Path | None = None,
    regen: bool | None = None,
) -> dict[str, Any]:
    """Copy a changed table onto config, or a changed config back onto the table."""
    queue_path = queue_fact or QUEUE_FACT
    budget_path = budget_fact or BUDGET_FACT
    if not queue_path.is_file():
        return cfg
    text = queue_path.read_text()
    specs = parse_queue_table(text)
    if not specs:
        return cfg
    current = [r for r in (cfg.get("buy_queue") or []) if isinstance(r, dict)]
    table_fp = _table_fp(specs)
    config_fp = _config_fp(current)
    state = _load_state()
    prev_table = state.get("table_fp")
    prev_config = state.get("config_fp")

    if prev_table is None or prev_config is None:
        if _same_identity(specs, current):
            stamped = _stamp_from_table(specs, current)
            if _config_fp(stamped) != config_fp:
                replace_buy_queue(cfg, stamped)
                config_fp = _config_fp(stamped)
            else:
                cfg["buy_queue"] = stamped
            _save_state(table_fp, config_fp)
        else:
            merged = _apply_specs(specs, current)
            replace_buy_queue(cfg, merged)
            _save_state(table_fp, _config_fp(merged))
        return cfg

    if table_fp == prev_table and config_fp == prev_config:
        if not _rows_unarmed(current) and not _has_legacy_match(current):
            return cfg
        stamped = _stamp_from_table(specs, current)
        replace_buy_queue(cfg, stamped)
        cfg["buy_queue"] = stamped
        _write_table_from_config(
            cfg_rows=stamped,
            specs=specs,
            queue_path=queue_path,
            queue_text=text,
            budget_path=budget_path,
            regen=regen,
        )
        rewritten = parse_queue_table(queue_path.read_text()) or specs
        _save_state(_table_fp(rewritten), _config_fp(stamped))
        return cfg

    if table_fp != prev_table and config_fp == prev_config:
        merged = _apply_specs(specs, current)
        replace_buy_queue(cfg, merged)
        cfg["buy_queue"] = merged
        _write_table_from_config(
            cfg_rows=merged,
            specs=specs,
            queue_path=queue_path,
            queue_text=text,
            budget_path=budget_path,
            regen=regen,
        )
        rewritten = parse_queue_table(queue_path.read_text()) or specs
        _save_state(_table_fp(rewritten), _config_fp(merged))
        return cfg

    # Config changed (a pull, a yes, or a box edit). Refresh the table from it.
    # A table edit in the same pass already won above, because that branch
    # runs only when config still matches the previous fingerprint.
    _write_table_from_config(
        cfg_rows=list(cfg.get("buy_queue") or []),
        specs=specs,
        queue_path=queue_path,
        queue_text=text,
        budget_path=budget_path,
        regen=regen,
    )
    rewritten = parse_queue_table(queue_path.read_text()) or specs
    _save_state(_table_fp(rewritten), _config_fp(list(cfg.get("buy_queue") or [])))
    return cfg


def _write_table_from_config(
    *,
    cfg_rows: list[dict[str, Any]],
    specs: list[dict[str, Any]],
    queue_path: Path,
    queue_text: str,
    budget_path: Path,
    regen: bool | None,
) -> None:
    by_id = {s["id"]: s for s in specs}
    rendered = _render_table(queue_text, by_id, cfg_rows)
    seeded = _seeded_line(cfg_rows)
    wrote = False
    if rendered is not None and rendered != queue_text:
        _write_fact(queue_path, _bump_frontmatter(_replace_seeded(rendered, seeded)))
        wrote = True
    elif _replace_seeded(queue_text, seeded) != queue_text:
        _write_fact(queue_path, _bump_frontmatter(_replace_seeded(queue_text, seeded)))
        wrote = True
    if budget_path.is_file():
        budget_text = budget_path.read_text()
        updated = _replace_seeded(budget_text, seeded)
        if updated != budget_text:
            _write_fact(budget_path, _bump_frontmatter(updated))
            wrote = True
    do_regen = wrote if regen is None else regen
    if do_regen and wrote and queue_path.parent == QUEUE_FACT.parent:
        _regen_indexes(queue_path.parent)

"""Monthly spend cull review: aggregate prior-month merchants and surface trim/cull candidates."""

from __future__ import annotations

import json
import os
import re
import urllib.request
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from .models import AlertEvent, Transaction

_DEFAULT_MODEL = "google/gemini-4-neon"
_GROK_ENV = Path("/etc/grok-mcp.env")
_ESSENTIAL_CATS = frozenset(
    {"rent", "housing", "mortgage", "utilities", "groceries", "taxes", "insurance"}
)


def _prior_month_ym(as_of: date) -> tuple[str, str]:
    """Return (target_ym, prev_ym) for the calendar month before `as_of` and the one before it."""
    first_this = as_of.replace(day=1)
    last_target = first_this - timedelta(days=1)
    first_target = last_target.replace(day=1)
    last_prev = first_target - timedelta(days=1)
    return last_target.strftime("%Y-%m"), last_prev.strftime("%Y-%m")


def _is_bill_merchant(name: str, bills: list[dict[str, Any]]) -> bool:
    low = name.lower()
    for bill in bills:
        pat = str(bill.get("match") or bill.get("name") or "").strip()
        if not pat:
            continue
        try:
            if re.search(pat, name, re.I):
                return True
        except re.error:
            if pat.lower() in low:
                return True
    return False


def build_cull_summary(
    txns: list[Transaction],
    bills: list[dict[str, Any]] | None,
    as_of: date,
) -> dict[str, Any]:
    """Aggregate prior-month spend by merchant/category without raw IDs or account numbers."""
    target_ym, prev_ym = _prior_month_ym(as_of)
    bill_list = list(bills or [])

    target_totals: dict[str, int] = defaultdict(int)
    target_counts: dict[str, int] = defaultdict(int)
    target_cats: dict[str, Counter[str]] = defaultdict(Counter)
    prev_totals: dict[str, int] = defaultdict(int)
    cat_totals: dict[str, int] = defaultdict(int)
    cat_counts: dict[str, int] = defaultdict(int)
    prev_cat_totals: dict[str, int] = defaultdict(int)

    for t in txns:
        if t.pending or t.transfer or t.excluded or t.amount_cents <= 0:
            continue
        ym = t.date[:7]
        if ym not in (target_ym, prev_ym):
            continue
        merch = t.display_name()
        cat = t.category or "Misc / Other"
        if ym == target_ym:
            target_totals[merch] += t.amount_cents
            target_counts[merch] += 1
            target_cats[merch][cat] += 1
            cat_totals[cat] += t.amount_cents
            cat_counts[cat] += 1
        else:
            prev_totals[merch] += t.amount_cents
            prev_cat_totals[cat] += t.amount_cents

    total_cents = sum(target_totals.values())
    prev_total_cents = sum(prev_totals.values())

    merchants = []
    for merch, cents in sorted(target_totals.items(), key=lambda kv: (-kv[1], kv[0])):
        cat = target_cats[merch].most_common(1)[0][0]
        prev_c = prev_totals.get(merch, 0)
        merchants.append(
            {
                "merchant": merch,
                "cents": cents,
                "count": target_counts[merch],
                "category": cat,
                "prev_cents": prev_c,
                "is_bill": _is_bill_merchant(merch, bill_list),
            }
        )

    categories = []
    for cat, cents in sorted(cat_totals.items(), key=lambda kv: (-kv[1], kv[0])):
        pct = round((cents / total_cents) * 100.0, 1) if total_cents > 0 else 0.0
        categories.append(
            {
                "category": cat,
                "cents": cents,
                "prev_cents": prev_cat_totals.get(cat, 0),
                "pct": pct,
                "count": cat_counts[cat],
            }
        )

    repeat_drips = [
        m for m in merchants if m["count"] >= 3 and not m["is_bill"]
    ][:8]
    spikes = [
        m
        for m in merchants
        if m["cents"] >= 3000
        and (
            (m["prev_cents"] > 0 and m["cents"] >= int(m["prev_cents"] * 1.5))
            or (m["prev_cents"] == 0 and m["cents"] >= 5000 and not m["is_bill"])
        )
    ][:8]
    bills_seen = [m for m in merchants if m["is_bill"]][:10]

    return {
        "target_ym": target_ym,
        "prev_ym": prev_ym,
        "total_cents": total_cents,
        "prev_total_cents": prev_total_cents,
        "categories": categories,
        "top_merchants": merchants[:12],
        "repeat_drips": repeat_drips,
        "spikes": spikes,
        "bills_seen": bills_seen,
        "top_categories": sorted(cat_totals.items(), key=lambda kv: -kv[1])[:8],
    }


def _read_openrouter_key() -> str:
    key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if key:
        return key
    if _GROK_ENV.is_file():
        for line in _GROK_ENV.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line.startswith("OPENROUTER_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def _deterministic_suggestions(summary: dict[str, Any]) -> list[str]:
    """High-signal deterministic fallback; returns [] when nothing genuinely stands out."""
    lines: list[str] = []
    for c in summary.get("categories", []):
        cat_low = c["category"].strip().lower()
        if any(e in cat_low for e in _ESSENTIAL_CATS):
            continue
        if c["pct"] >= 20.0 and c["cents"] >= 15000:
            lines.append(
                f"- {c['category']} took {c['pct']:.0f}% of total spend (${c['cents'] / 100:,.0f}) — too high, dial it back."
            )
        elif (
            c["prev_cents"] > 0
            and c["cents"] >= 15000
            and c["cents"] >= int(c["prev_cents"] * 1.5)
        ):
            lines.append(
                f"- {c['category']} jumped to ${c['cents'] / 100:,.0f} ({c['pct']:.0f}% of spend, up from ${c['prev_cents'] / 100:,.0f}) — check what crept up and cap it."
            )
    for m in summary["spikes"][:2]:
        if m["is_bill"]:
            continue
        if m["prev_cents"] > 0 and m["cents"] >= 10000 and m["cents"] >= m["prev_cents"] * 2:
            lines.append(
                f"- {m['merchant']} ({m['category']}) doubled to ${m['cents'] / 100:,.0f} vs ${m['prev_cents'] / 100:,.0f} prior — worth auditing."
            )
    return lines[:4]


def _is_none_reply(text: str) -> bool:
    return bool(re.fullmatch(r"[\W_]*none[\W_]*", text.strip(), re.I))


def llm_cull_suggestions(summary: dict[str, Any], *, timeout_s: int = 45) -> tuple[list[str], str]:
    """Ask OpenRouter for blunt, high-signal cull callouts; returns [] if nothing actionable."""
    if summary.get("total_cents", 0) <= 0:
        return [], "empty"
    key = _read_openrouter_key()
    if not key:
        return _deterministic_suggestions(summary), "deterministic (no OPENROUTER_API_KEY)"

    compact = {
        "month": summary["target_ym"],
        "total_usd": round(summary["total_cents"] / 100, 2),
        "prev_total_usd": round(summary.get("prev_total_cents", 0) / 100, 2),
        "categories": [
            {
                "category": c["category"],
                "usd": round(c["cents"] / 100, 2),
                "pct_of_spend": c["pct"],
                "prev_usd": round(c["prev_cents"] / 100, 2),
                "count": c["count"],
            }
            for c in summary.get("categories", [])[:12]
        ],
        "top_merchants": [
            {
                "merchant": m["merchant"],
                "usd": round(m["cents"] / 100, 2),
                "count": m["count"],
                "cat": m["category"],
                "prev_usd": round(m["prev_cents"] / 100, 2),
                "bill": m["is_bill"],
            }
            for m in summary["top_merchants"]
        ],
        "spikes": [
            {
                "merchant": m["merchant"],
                "usd": round(m["cents"] / 100, 2),
                "prev_usd": round(m["prev_cents"] / 100, 2),
                "cat": m["category"],
            }
            for m in summary["spikes"]
        ],
    }
    prompt = (
        "You are a blunt, high-signal personal-finance co-admin reviewing prior-month spend. "
        "Flag ONLY genuinely actionable problems worth changing — e.g. a discretionary category "
        "eating too large a share of total spend ('you spent 25% on car/dining — too much, slow it down'), "
        "a real lifestyle-creep jump vs prior month, overlapping/forgotten subscriptions, or obvious waste.\n"
        "Strict rules:\n"
        "- NEVER just restate big spend or merchant counts (never write filler like 'you spent $X across 5 transit txns').\n"
        "- Skip normal fixed/essential spend (rent, utilities, groceries, expected bills) unless there is an obvious abnormal spike or waste.\n"
        "- If nothing genuinely worth acting on stands out, reply with ONLY the exact word: NONE\n"
        "- Otherwise, write 1 to 4 blunt, direct bullet points (starting with '- '). Lead with the % of spend or concrete dollar delta and what to cut or cap.\n\n"
        f"Data:\n{json.dumps(compact)}"
    )
    model = os.environ.get("CULL_REVIEW_MODEL", _DEFAULT_MODEL)
    payload = json.dumps(
        {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 2000,
            "temperature": 0.2,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions",
        data=payload,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        text = str(data["choices"][0]["message"]["content"] or "").strip()
        if not text or _is_none_reply(text):
            return [], f"llm ({model}) — nothing actionable"
        bullets = [ln.strip() for ln in text.splitlines() if ln.strip().startswith(("-", "*", "•"))]
        if not bullets:
            bullets = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if bullets:
            return bullets[:5], f"llm ({model})"
    except Exception:
        pass
    return _deterministic_suggestions(summary), "deterministic (llm fallback)"


def cull_review_event(
    txns: list[Transaction],
    cfg: dict[str, Any],
    *,
    as_of: date,
    use_llm: bool = True,
) -> AlertEvent | None:
    """Build the monthly spend-cull review email AlertEvent, or None if nothing actionable."""
    summary = build_cull_summary(txns, cfg.get("bills"), as_of)
    if summary["total_cents"] <= 0:
        return None
    ym = summary["target_ym"]
    if use_llm:
        suggestions, _source = llm_cull_suggestions(summary)
    else:
        suggestions = _deterministic_suggestions(summary)
    if not suggestions:
        return None

    lines = [
        f"Monthly spend cull review ({ym})",
        f"Total spend: ${summary['total_cents'] / 100:,.2f}",
        "",
        *suggestions,
    ]
    major_cats = [c for c in summary["categories"] if c["pct"] >= 5.0][:6]
    if major_cats:
        lines.append("")
        lines.append("Category shares (>=5%):")
        for c in major_cats:
            prev_s = f" (prev ${c['prev_cents'] / 100:,.0f})" if c["prev_cents"] else ""
            lines.append(
                f"  {c['category'][:28]:<28} {c['pct']:>5.1f}%  ${c['cents'] / 100:>8,.2f}{prev_s}"
            )
    return AlertEvent(
        kind="cull_review",
        subject=f"Budget Bot: {ym} spend cull review",
        body="\n".join(lines) + "\n",
        key=f"cull_review|{ym}",
    )

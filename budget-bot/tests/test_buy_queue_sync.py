#!/usr/bin/env python3
"""Astra table and config.buy_queue reconcile both ways."""

from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from budget_bot.buy_queue_sync import reconcile_buy_queue

FACT = """---
id: budget-bot-buy-queue
name: budget-bot-buy-queue
version: 4
updated: 2026-09-22T00:00:00.000Z
---
### Order now

| Rank | Item | ~$ | Merchant (auto-pull) | Notes |
|------|------|----|----------------------|-------|
| 1 | Maro toe socks 6pk | 90 | Maro | id:maro-toe-socks. 3 natural |
| 2 | Rice cooker | 100 | Costco | id:rice-cooker. juicy rice |

**Seeded matcher rows (box config, reconciled each pass):** stale.
"""

BUDGET = """---
id: budget-bot
name: budget-bot
version: 2
updated: 2026-09-22T00:00:00.000Z
---
**Seeded matcher rows (box config, reconciled each pass):** stale.
"""

QUEUE = [
    {
        "amount_cents": 9000,
        "id": "maro-toe-socks",
        "match": "MARO|TOE.?SOCK",
        "name": "Maro toe socks 6pk",
    },
    {
        "amount_cents": 10000,
        "id": "rice-cooker",
        "match": r"COSTCO WHSE|WWW\s*COSTCO|COSTCO\.COM",
        "not_before": "2026-09-22",
        "name": "Rice cooker",
    },
]


class TestReconcile(unittest.TestCase):
    def _run(self, root: Path, cfg: dict) -> dict:
        with patch("budget_bot.buy_queue_sync.state_dir", lambda: root), patch(
            "budget_bot.config.config_path", lambda: root / "config.json"
        ):
            return reconcile_buy_queue(
                cfg,
                queue_fact=root / "queue.md",
                budget_fact=root / "budget.md",
                regen=False,
            )

    def test_first_pass_stamps_costco_ask_and_keeps_regex(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "queue.md").write_text(FACT)
            (root / "budget.md").write_text(BUDGET)
            (root / "config.json").write_text(json.dumps({"buy_queue": QUEUE, "hardcap_cents": 1}))
            cfg = {"buy_queue": [dict(r) for r in QUEUE], "hardcap_cents": 1}
            out = self._run(root, cfg)
            rice = next(r for r in out["buy_queue"] if r["id"] == "rice-cooker")
            maro = next(r for r in out["buy_queue"] if r["id"] == "maro-toe-socks")
            self.assertTrue(rice["confirm"])
            self.assertEqual(rice["merchant"], "Costco")
            self.assertIn("COSTCO WHSE", rice["match"])
            self.assertEqual(rice["not_before"], "2026-09-22")
            self.assertFalse(maro["confirm"])
            self.assertEqual(maro["match"], "MARO|TOE.?SOCK")
            # Prose stays put on the stamp pass.
            self.assertIn("juicy rice", (root / "queue.md").read_text())
            again = self._run(root, json.loads((root / "config.json").read_text()))
            self.assertEqual(again["buy_queue"], out["buy_queue"])

    def test_table_price_edit_keeps_regex(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "queue.md").write_text(FACT)
            (root / "budget.md").write_text(BUDGET)
            (root / "config.json").write_text(json.dumps({"buy_queue": QUEUE}))
            cfg = {"buy_queue": [dict(r) for r in QUEUE]}
            self._run(root, cfg)
            text = (root / "queue.md").read_text().replace("| 90 |", "| 95 |")
            (root / "queue.md").write_text(text)
            cfg = json.loads((root / "config.json").read_text())
            out = self._run(root, cfg)
            maro = next(r for r in out["buy_queue"] if r["id"] == "maro-toe-socks")
            self.assertEqual(maro["amount_cents"], 9500)
            self.assertEqual(maro["match"], "MARO|TOE.?SOCK")

    def test_config_drop_removes_table_row(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "queue.md").write_text(FACT)
            (root / "budget.md").write_text(BUDGET)
            (root / "config.json").write_text(json.dumps({"buy_queue": QUEUE}))
            cfg = {"buy_queue": [dict(r) for r in QUEUE]}
            self._run(root, cfg)
            cfg = json.loads((root / "config.json").read_text())
            cfg["buy_queue"] = [r for r in cfg["buy_queue"] if r["id"] != "rice-cooker"]
            (root / "config.json").write_text(json.dumps(cfg))
            out = self._run(root, cfg)
            text = (root / "queue.md").read_text()
            self.assertNotIn("rice-cooker", text)
            self.assertIn("maro-toe-socks", text)
            self.assertIn("3 natural", text)
            self.assertEqual([r["id"] for r in out["buy_queue"]], ["maro-toe-socks"])
            self.assertIn("Maro toe socks", (root / "budget.md").read_text())
            self.assertNotIn("Rice cooker", (root / "budget.md").read_text())

    def test_blank_merchant_row_amount_asks(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            extra = FACT.replace(
                "| 2 | Rice cooker | 100 | Costco | id:rice-cooker. juicy rice |\n",
                "| 2 | Rice cooker | 100 | Costco | id:rice-cooker. juicy rice |\n"
                "| 3 | Headphones | 40 |  | id:headphones. someday |\n",
            )
            (root / "queue.md").write_text(extra)
            (root / "budget.md").write_text(BUDGET)
            (root / "config.json").write_text(json.dumps({"buy_queue": QUEUE}))
            cfg = {"buy_queue": [dict(r) for r in QUEUE]}
            # Baseline first, then the table gains a row.
            self._run(root, cfg)
            (root / "queue.md").write_text(extra)
            cfg = json.loads((root / "config.json").read_text())
            out = self._run(root, cfg)
            phones = next(r for r in out["buy_queue"] if r["id"] == "headphones")
            self.assertEqual(phones["match"], "")
            self.assertTrue(phones.get("confirm"))
            self.assertTrue(phones.get("not_before"))

    def test_pri_bands_survive_a_clear(self):
        """A clear removes the row and leaves A/B/C on the others.

        Price order must not promote a cheap B row over an expensive A row.
        """
        fact = """---
id: budget-bot-buy-queue
version: 1
updated: 2026-10-08T00:00:00.000Z
---
### Order now

| Pri | Item | ~$ | Merchant (auto-pull) | Notes |
|-----|------|----|----------------------|-------|
| A | US Mobile annual | 280 | US Mobile | id:us-mobile-annual. plan |
| B | Maro toe socks 6pk | 90 | Maro | id:maro-toe-socks. 3 natural |
| C | Window tinting | 500 |  | id:window-tint. no windshield |

**Seeded matcher rows (box config, reconciled each pass):** stale.
"""
        queue = [
            {"id": "us-mobile-annual", "name": "US Mobile annual", "amount_cents": 28000, "match": "US MOBILE", "merchant": "US Mobile"},
            {"id": "maro-toe-socks", "name": "Maro toe socks 6pk", "amount_cents": 9000, "match": "MARO", "merchant": "Maro"},
            {"id": "window-tint", "name": "Window tinting", "amount_cents": 50000, "match": "", "merchant": ""},
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "queue.md").write_text(fact)
            (root / "budget.md").write_text(BUDGET)
            (root / "config.json").write_text(json.dumps({"buy_queue": queue}))
            cfg = {"buy_queue": [dict(r) for r in queue]}
            self._run(root, cfg)
            cfg = json.loads((root / "config.json").read_text())
            cfg["buy_queue"] = [r for r in cfg["buy_queue"] if r["id"] != "us-mobile-annual"]
            (root / "config.json").write_text(json.dumps(cfg))
            out = self._run(root, cfg)
            text = (root / "queue.md").read_text()
            self.assertNotIn("us-mobile-annual", text)
            self.assertIn("| B | Maro toe socks 6pk | 90 | Maro |", text)
            self.assertIn("| C | Window tinting | 500 |  |", text)
            self.assertLess(text.index("| B | Maro"), text.index("| C | Window"))
            self.assertIn("3 natural", text)
            self.assertIn("no windshield", text)
            self.assertIn("Window tinting $500 (amount ask)", text)
            self.assertEqual([r["id"] for r in out["buy_queue"]], ["maro-toe-socks", "window-tint"])
            tint = next(r for r in out["buy_queue"] if r["id"] == "window-tint")
            self.assertEqual(tint["match"], "")
            self.assertTrue(tint.get("confirm"))
            self.assertTrue(tint.get("not_before"))

    def test_pri_table_add_reaches_config(self):
        fact = """---
id: budget-bot-buy-queue
version: 1
updated: 2026-10-08T00:00:00.000Z
---
### Order now

| Pri | Item | ~$ | Merchant (auto-pull) | Notes |
|-----|------|----|----------------------|-------|
| B | Maro toe socks 6pk | 90 | Maro | id:maro-toe-socks. 3 natural |

**Seeded matcher rows (box config, reconciled each pass):** stale.
"""
        added = fact.replace(
            "| B | Maro toe socks 6pk | 90 | Maro | id:maro-toe-socks. 3 natural |\n",
            "| A | US Mobile annual | 280 | US Mobile | id:us-mobile-annual. plan |\n"
            "| B | Maro toe socks 6pk | 90 | Maro | id:maro-toe-socks. 3 natural |\n",
        )
        queue = [
            {"id": "maro-toe-socks", "name": "Maro toe socks 6pk", "amount_cents": 9000, "match": "MARO|TOE.?SOCK", "merchant": "Maro"},
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "queue.md").write_text(fact)
            (root / "budget.md").write_text(BUDGET)
            (root / "config.json").write_text(json.dumps({"buy_queue": queue}))
            self._run(root, {"buy_queue": [dict(r) for r in queue]})
            (root / "queue.md").write_text(added)
            cfg = json.loads((root / "config.json").read_text())
            out = self._run(root, cfg)
            phone = next(r for r in out["buy_queue"] if r["id"] == "us-mobile-annual")
            maro = next(r for r in out["buy_queue"] if r["id"] == "maro-toe-socks")
            self.assertEqual(phone["match"], r"US[\s\-]*Mobile")
            self.assertTrue(re.search(phone["match"], "USMOBILE RENEWAL", re.I))
            self.assertTrue(re.search(phone["match"], "US-MOBILE", re.I))
            self.assertTrue(re.search(phone["match"], "US Mobile", re.I))
            self.assertFalse(phone.get("confirm"))
            self.assertEqual(maro["match"], "MARO|TOE.?SOCK")
            text = (root / "queue.md").read_text()
            self.assertLess(text.index("| A | US Mobile"), text.index("| B | Maro"))

    def test_ask_note_confirms_and_keeps_floor(self):
        """The Notes word ask makes that row confirm. A price edit keeps it."""
        fact = """---
id: budget-bot-buy-queue
version: 1
updated: 2026-10-08T00:00:00.000Z
---
### Order now

| Pri | Item | ~$ | Merchant (auto-pull) | Notes |
|-----|------|----|----------------------|-------|
| A | Welding helmet | 60 | Amazon | id:welding-helmet. Ask before clear. |

**Seeded matcher rows (box config, reconciled each pass):** stale.
"""
        priced = fact.replace("| 60 |", "| 65 |")
        queue = [
            {
                "id": "welding-helmet",
                "name": "Welding helmet",
                "amount_cents": 6000,
                "merchant": "Amazon",
                "match": "Amazon",
                "confirm": False,
                "not_before": "2026-10-16",
            }
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "queue.md").write_text(fact)
            (root / "budget.md").write_text(BUDGET)
            (root / "config.json").write_text(json.dumps({"buy_queue": queue}))
            out = self._run(root, {"buy_queue": [dict(r) for r in queue]})
            helmet = next(r for r in out["buy_queue"] if r["id"] == "welding-helmet")
            self.assertTrue(helmet["confirm"])
            self.assertEqual(helmet["match"], "Amazon")
            self.assertEqual(helmet["not_before"], "2026-10-16")
            (root / "queue.md").write_text(priced)
            cfg = json.loads((root / "config.json").read_text())
            out = self._run(root, cfg)
            helmet = next(r for r in out["buy_queue"] if r["id"] == "welding-helmet")
            self.assertEqual(helmet["amount_cents"], 6500)
            self.assertTrue(helmet["confirm"])
            self.assertEqual(helmet["not_before"], "2026-10-16")
            text = (root / "queue.md").read_text()
            self.assertIn("Ask before clear", text)
            self.assertIn("Amazon (ask)", text)

    def test_added_date_in_table_stamps_not_before(self):
        """Table notes with 'Added YYYY-MM-DD' stamp not_before into config."""
        fact = """---
id: budget-bot-buy-queue
version: 1
updated: 2026-11-10T00:00:00.000Z
---
### Order now

| Pri | Item | ~$ | Merchant (auto-pull) | Notes |
|-----|------|----|----------------------|-------|
| A | Miller P100 filters (pair) | 35 | Amazon | id:miller-p100-filters. Added 2026-11-10. Ask before clear. |
| A | Books | 20 | eBay | id:books-ebay. Added 2026-11-07. Ask before clear. |

**Seeded matcher rows (box config, reconciled each pass):** stale.
"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "queue.md").write_text(fact)
            (root / "budget.md").write_text(BUDGET)
            (root / "config.json").write_text(json.dumps({"buy_queue": []}))
            out = self._run(root, {"buy_queue": []})
            miller = next(r for r in out["buy_queue"] if r["id"] == "miller-p100-filters")
            books = next(r for r in out["buy_queue"] if r["id"] == "books-ebay")
            self.assertEqual(miller["not_before"], "2026-11-10")
            self.assertTrue(miller["confirm"])
            self.assertEqual(books["not_before"], "2026-11-07")
            self.assertTrue(books["confirm"])

    def test_legacy_rows_missing_not_before_stamped_safely(self):
        """Existing legacy rows in config without not_before get stamped safely."""
        fact = """---
id: budget-bot-buy-queue
version: 1
updated: 2026-11-10T00:00:00.000Z
---
### Order now

| Pri | Item | ~$ | Merchant (auto-pull) | Notes |
|-----|------|----|----------------------|-------|
| A | Maro toe socks 6pk | 90 | Maro | id:maro-toe-socks. |
| A | Miller P100 filters (pair) | 35 | Amazon | id:miller-p100-filters. Added 2026-11-10. Ask. |

**Seeded matcher rows (box config, reconciled each pass):** stale.
"""
        legacy_queue = [
            {"id": "maro-toe-socks", "name": "Maro toe socks 6pk", "amount_cents": 9000, "match": "MARO", "merchant": "Maro"},
            {"id": "miller-p100-filters", "name": "Miller P100 filters (pair)", "amount_cents": 3500, "match": "Amazon", "merchant": "Amazon", "confirm": True},
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "queue.md").write_text(fact)
            (root / "budget.md").write_text(BUDGET)
            (root / "config.json").write_text(json.dumps({"buy_queue": legacy_queue}))
            out = self._run(root, {"buy_queue": [dict(r) for r in legacy_queue]})
            miller = next(r for r in out["buy_queue"] if r["id"] == "miller-p100-filters")
            maro = next(r for r in out["buy_queue"] if r["id"] == "maro-toe-socks")
            # Miller takes explicit Added date from table notes
            self.assertEqual(miller["not_before"], "2026-11-10")
            # Maro without explicit Added takes today PT date as floor
            self.assertTrue(maro.get("not_before"))
            self.assertEqual(len(maro["not_before"]), 10)

    def test_missing_or_zero_price_not_accepted_silently(self):
        from budget_bot.buy_queue_sync import parse_queue_table
        from budget_bot.buy_queue import _row_matchable

        bad_table = """### Order now

| Pri | Item | ~$ | Merchant (auto-pull) | Notes |
|-----|------|----|----------------------|-------|
| A | Missing price item |  | Amazon | id:missing-price |
| B | Zero price item | 0 | eBay | id:zero-price |
| B | Valid display item | 45 | Gaucho Ninja | id:valid-display. display-only |
"""
        with self.assertRaises(ValueError):
            parse_queue_table(bad_table, strict=True)

        with self.assertWarns(UserWarning):
            rows = parse_queue_table(bad_table)
        assert rows is not None
        self.assertEqual([r["id"] for r in rows], ["valid-display"])
        self.assertTrue(rows[0]["display_only"])
        self.assertFalse(_row_matchable({"id": "valid-display", "amount_cents": 4500, "match": "Gaucho", "display_only": True}))
        self.assertFalse(_row_matchable({"id": "zero-price", "amount_cents": 0, "match": "eBay"}))


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Buy-queue auto-pull: named + amount only; never opaque MasterMoney."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from budget_bot.buy_queue import (
    apply_buy_queue_pulls,
    buy_queue_ask_events,
    persist_buy_queue_pulls,
    proposed_buy_queue_asks,
    proposed_buy_queue_pulls,
)
from budget_bot.models import Transaction


QUEUE = [
    {
        "id": "honda-oil",
        "name": "Mostly Honda oil change",
        "amount_cents": 12403,
        "match": r"MOSTLY\s*HONDA",
    },
    {
        "id": "us-mobile-annual",
        "name": "US Mobile annual",
        "amount_cents": 28000,
        "match": r"US MOBILE",
    },
    {
        "id": "supergrok-annual",
        "name": "SuperGrok annual",
        "amount_cents": 30000,
        "match": r"GROK|\\bXAI\\b",
    },
]


def _t(**kw) -> Transaction:
    base = dict(
        id="t1",
        date="2026-09-20",
        amount_cents=12403,
        name="MOSTLY HONDA",
        merchant_name="MOSTLY HONDA",
        institution="alliant-credit-union",
    )
    base.update(kw)
    return Transaction(**base)


class TestProposedPulls(unittest.TestCase):
    def test_named_amount_pulls(self):
        pulls = proposed_buy_queue_pulls(QUEUE, [_t()])
        self.assertEqual([p["id"] for p in pulls], ["honda-oil"])
        self.assertEqual(pulls[0]["txn_id"], "t1")

    def test_opaque_mastermoney_never_pulls(self):
        t = _t(
            name="Withdrawal Debit Card MasterMoney Card",
            merchant_name="Withdrawal Debit Card MasterMoney Card",
            amount_cents=12403,
        )
        self.assertEqual(proposed_buy_queue_pulls(QUEUE, [t]), [])

    def test_monthly_us_mobile_does_not_pull_annual(self):
        t = _t(
            id="usm",
            name="US MOBILE",
            merchant_name="US MOBILE",
            amount_cents=2700,
        )
        self.assertEqual(proposed_buy_queue_pulls(QUEUE, [t]), [])

    def test_named_annual_us_mobile_pulls(self):
        t = _t(
            id="usm-yr",
            name="US MOBILE",
            merchant_name="US MOBILE",
            amount_cents=28000,
        )
        pulls = proposed_buy_queue_pulls(QUEUE, [t])
        self.assertEqual([p["id"] for p in pulls], ["us-mobile-annual"])

    def test_amount_only_does_not_pull(self):
        t = _t(name="Amazon", merchant_name="Amazon", amount_cents=12403)
        self.assertEqual(proposed_buy_queue_pulls(QUEUE, [t]), [])

    def test_pending_and_transfer_skipped(self):
        self.assertEqual(
            proposed_buy_queue_pulls(QUEUE, [_t(pending=True)]),
            [],
        )
        self.assertEqual(
            proposed_buy_queue_pulls(QUEUE, [_t(transfer=True, excluded=True)]),
            [],
        )

    def test_one_txn_one_row_closest_amount_asks_strongest(self):
        q = [
            {
                "id": "a",
                "name": "A",
                "amount_cents": 12000,
                "match": r"NORELCO",
            },
            {
                "id": "b",
                "name": "B",
                "amount_cents": 12500,
                "match": r"NORELCO",
            },
        ]
        t = _t(name="NORELCO", merchant_name="NORELCO", amount_cents=12400)
        self.assertEqual(proposed_buy_queue_pulls(q, [t]), [])
        asks = proposed_buy_queue_asks(q, [t])
        self.assertEqual([a["id"] for a in asks], ["b"])
        self.assertTrue(asks[0]["ambiguous"])

    def test_one_row_multiple_txns_asks_strongest(self):
        q = [
            {
                "id": "norelco",
                "name": "Norelco",
                "amount_cents": 12500,
                "match": r"NORELCO",
            }
        ]
        t1 = _t(id="t1", name="NORELCO", merchant_name="NORELCO", amount_cents=12000)
        t2 = _t(id="t2", name="NORELCO", merchant_name="NORELCO", amount_cents=12400)
        self.assertEqual(proposed_buy_queue_pulls(q, [t1, t2]), [])
        asks = proposed_buy_queue_asks(q, [t1, t2])
        self.assertEqual([(a["id"], a["txn_id"]) for a in asks], [("norelco", "t2")])
        self.assertTrue(asks[0]["ambiguous"])

    def test_not_before_skips_older_ledger_hit(self):
        row = {
            "id": "rice-cooker",
            "name": "Rice cooker",
            "amount_cents": 10000,
            "match": r"COSTCO WHSE|WWW\s*COSTCO|COSTCO\.COM",
            "not_before": "2026-09-22",
        }
        old = _t(
            id="whse-apr",
            date="2026-04-01",
            name="COSTCO WHSE #06 CONCORD",
            merchant_name="COSTCO WHSE #06",
            amount_cents=10060,
        )
        gas = _t(
            id="gas",
            date="2026-09-23",
            name="COSTCO GAS #066",
            merchant_name="COSTCO GAS",
            amount_cents=10000,
        )
        bought = _t(
            id="whse-new",
            date="2026-09-22",
            name="COSTCO WHSE #06",
            merchant_name="COSTCO WHSE",
            amount_cents=9900,
        )
        self.assertEqual(proposed_buy_queue_pulls([row], [old, gas]), [])
        pulls = proposed_buy_queue_pulls([row], [old, bought])
        self.assertEqual([p["id"] for p in pulls], ["rice-cooker"])
        self.assertEqual(pulls[0]["txn_id"], "whse-new")

    def test_added_date_inclusive_matching_auto_clear(self):
        row = {
            "id": "booda-soap-butter",
            "name": "Soap + Booda Butter",
            "amount_cents": 7400,
            "merchant": "Booda Organics",
            "match": r"Booda\s*Organics",
            "not_before": "2026-11-01",
            "confirm": False,
        }
        old_txn = _t(
            id="old-soap",
            date="2026-10-31",
            name="BOODA ORGANICS",
            merchant_name="BOODA ORGANICS",
            amount_cents=7400,
        )
        same_day_txn = _t(
            id="sameday-soap",
            date="2026-11-01",
            name="BOODA ORGANICS",
            merchant_name="BOODA ORGANICS",
            amount_cents=7400,
        )
        future_txn = _t(
            id="future-soap",
            date="2026-11-05",
            name="BOODA ORGANICS",
            merchant_name="BOODA ORGANICS",
            amount_cents=7400,
        )
        # Historical purchase is never matched (prior to added date)
        self.assertEqual(proposed_buy_queue_pulls([row], [old_txn]), [])
        # Same-day purchase is inclusive and matches
        pulls = proposed_buy_queue_pulls([row], [same_day_txn])
        self.assertEqual([p["id"] for p in pulls], ["booda-soap-butter"])
        self.assertEqual(pulls[0]["txn_id"], "sameday-soap")
        # Future purchase matches
        pulls_fut = proposed_buy_queue_pulls([row], [future_txn])
        self.assertEqual([p["id"] for p in pulls_fut], ["booda-soap-butter"])
        self.assertEqual(pulls_fut[0]["txn_id"], "future-soap")

    def test_miller_filters_false_pushover_prevented_and_sameday_matches(self):
        miller = {
            "id": "miller-p100-filters",
            "name": "Miller P100 filters (pair)",
            "amount_cents": 3500,
            "merchant": "Amazon",
            "match": "Amazon",
            "confirm": True,
            "not_before": "2026-11-10",
        }
        march_amazon = _t(
            id="imp-9ec1c84b3e657a48",
            date="2026-03-20",
            name="AMAZON.COM* 9E1C84",
            merchant_name="Amazon",
            amount_cents=3499,
        )
        nov10_amazon = _t(
            id="amazon-today",
            date="2026-11-10",
            name="AMAZON.COM* TODAY",
            merchant_name="Amazon",
            amount_cents=3499,
        )
        # The March 20 transaction must NEVER match or generate ask notifications
        self.assertEqual(proposed_buy_queue_asks([miller], [march_amazon]), [])
        self.assertEqual(buy_queue_ask_events([miller], [march_amazon]), [])
        self.assertEqual(proposed_buy_queue_pulls([miller], [march_amazon]), [])

        # A same-day purchase (Nov 10) must match and ask
        asks = proposed_buy_queue_asks([miller], [nov10_amazon])
        self.assertEqual(len(asks), 1)
        self.assertEqual(asks[0]["id"], "miller-p100-filters")
        self.assertEqual(asks[0]["txn_id"], "amazon-today")
        events = buy_queue_ask_events([miller], [nov10_amazon])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].key, "buyq-ask:miller-p100-filters:amazon-today")

    def test_costco_confirm_asks_and_does_not_clear(self):
        row = {
            "id": "rice-cooker",
            "name": "Rice cooker",
            "amount_cents": 10000,
            "merchant": "Costco",
            "match": r"COSTCO WHSE|WWW\s*COSTCO|COSTCO\.COM",
            "not_before": "2026-09-22",
            "confirm": True,
        }
        old = _t(
            id="old",
            date="2026-04-01",
            name="COSTCO WHSE #06",
            merchant_name="COSTCO WHSE",
            amount_cents=10060,
        )
        gas = _t(
            id="gas",
            date="2026-09-23",
            name="COSTCO GAS #066",
            merchant_name="COSTCO GAS",
            amount_cents=10500,
        )
        trip = _t(
            id="whse",
            date="2026-09-23",
            name="COSTCO WHSE #06",
            merchant_name="COSTCO WHSE",
            amount_cents=10500,
        )
        philips = {
            "id": "norelco-bt7670",
            "name": "Philips Norelco Beard Trimmer 7000",
            "amount_cents": 12000,
            "merchant": "Philips",
            "match": "PHILIPS|NORELCO",
        }
        bought = _t(
            id="trim",
            date="2026-09-23",
            name="PHILIPS NORELCO",
            merchant_name="PHILIPS",
            amount_cents=12000,
        )
        queue = [row, philips]
        self.assertEqual(proposed_buy_queue_pulls(queue, [old, gas, trip]), [])
        self.assertEqual(
            [a["txn_id"] for a in proposed_buy_queue_asks(queue, [old, gas, trip])],
            ["whse"],
        )
        pulls = proposed_buy_queue_pulls(queue, [trip, bought])
        self.assertEqual([p["id"] for p in pulls], ["norelco-bt7670"])
        events = buy_queue_ask_events(queue, [trip])
        self.assertEqual(events[0].kind, "buy_queue_ask")
        self.assertEqual(events[0].payload["push_priority"], 0)
        self.assertIn("Costco $105", events[0].body)
        self.assertNotIn("WHSE", events[0].body)
        self.assertNotIn("Grok", events[0].body)
        self.assertEqual(events[0].payload["open_url_title"], "Yes or no")

    def test_blank_merchant_asks_and_does_not_clear(self):
        row = {
            "id": "window-tint",
            "name": "Window tinting",
            "amount_cents": 50000,
            "merchant": "",
            "match": "",
            "confirm": True,
            "not_before": "2026-11-05",
        }
        t = _t(
            id="tint-shop",
            date="2026-11-05",
            name="EAST BAY TINT",
            merchant_name="EAST BAY TINT",
            amount_cents=50000,
        )
        old = _t(
            id="old-tint",
            date="2026-10-01",
            name="EAST BAY TINT",
            merchant_name="EAST BAY TINT",
            amount_cents=50000,
        )
        pending = _t(
            id="pend",
            date="2026-11-05",
            name="EAST BAY TINT",
            merchant_name="EAST BAY TINT",
            amount_cents=50000,
            pending=True,
        )
        opaque = _t(
            id="mm",
            date="2026-11-05",
            name="Withdrawal Debit Card MasterMoney Card",
            merchant_name="Withdrawal Debit Card MasterMoney Card",
            amount_cents=50000,
        )
        self.assertEqual(proposed_buy_queue_pulls([row], [t, old, pending, opaque]), [])
        asks = proposed_buy_queue_asks([row], [t, old, pending, opaque])
        self.assertEqual([a["txn_id"] for a in asks], ["tint-shop"])
        events = buy_queue_ask_events([row], [t])
        self.assertEqual(events[0].key, "buyq-ask:window-tint:tint-shop")
        self.assertIn("EAST BAY TINT $500", events[0].body)
        self.assertIn("Listed at $500", events[0].body)
        self.assertEqual(events[0].payload["push_priority"], 0)

    def test_unarmed_blank_row_does_not_match(self):
        row = {
            "id": "headphones",
            "name": "Headphones",
            "amount_cents": 4000,
            "merchant": "",
            "match": "",
        }
        t = _t(name="AMAZON", merchant_name="AMAZON", amount_cents=4000)
        self.assertEqual(proposed_buy_queue_pulls([row], [t]), [])
        self.assertEqual(proposed_buy_queue_asks([row], [t]), [])

    def test_named_match_with_eligible_amount_row_asks_stronger_and_skips_ineligible(self):
        laptop = {
            "id": "x1-carbon-g9",
            "name": "Lenovo X1 Carbon gen 9",
            "amount_cents": 50000,
            "merchant": "eBay",
            "match": "eBay",
        }
        tint = {
            "id": "window-tint",
            "name": "Window tinting",
            "amount_cents": 50000,
            "merchant": "",
            "match": "",
            "confirm": True,
            "not_before": "2026-11-05",
        }
        t = _t(
            id="ebay",
            date="2026-11-05",
            name="EBAY",
            merchant_name="EBAY",
            amount_cents=50000,
        )
        # Both pass eligibility (mixed rank: rank 0 laptop + rank 1 tint) -> ask stronger, no auto-pull.
        self.assertEqual(proposed_buy_queue_pulls([laptop, tint], [t]), [])
        asks = proposed_buy_queue_asks([laptop, tint], [t])
        self.assertEqual([a["id"] for a in asks], ["x1-carbon-g9"])
        self.assertTrue(asks[0]["ambiguous"])

        # When the rank-1 row is NOT eligible (date before not_before), the rank-0 row auto-pulls.
        tint_later = {**tint, "not_before": "2026-11-10"}
        self.assertEqual(
            [p["id"] for p in proposed_buy_queue_pulls([laptop, tint_later], [t])],
            ["x1-carbon-g9"],
        )
        self.assertEqual(proposed_buy_queue_asks([laptop, tint_later], [t]), [])

    def test_same_pass_fallback_does_not_auto_claim_when_stronger_needs_confirm(self):
        stronger = {
            "id": "ebay-laptop",
            "name": "Laptop",
            "amount_cents": 50000,
            "merchant": "eBay",
            "match": "eBay",
            "confirm": True,
        }
        fallback = {
            "id": "ebay-dock",
            "name": "Dock",
            "amount_cents": 52000,
            "merchant": "eBay",
            "match": "eBay",
        }
        t1 = _t(id="e1", date="2026-11-05", name="EBAY", merchant_name="EBAY", amount_cents=50000)
        t2 = _t(id="e2", date="2026-11-06", name="EBAY", merchant_name="EBAY", amount_cents=52000)
        self.assertEqual(proposed_buy_queue_pulls([stronger, fallback], [t1]), [])
        self.assertEqual(
            [a["id"] for a in proposed_buy_queue_asks([stronger, fallback], [t1])],
            ["ebay-laptop"],
        )
        # Even with a second matching charge in the same pass, fallback must not auto-claim.
        self.assertEqual(proposed_buy_queue_pulls([stronger, fallback], [t1, t2]), [])

    def test_overlapping_amount_asks_closest_wins(self):
        tax = {
            "id": "expected-tax",
            "name": "Expected tax",
            "amount_cents": 45000,
            "merchant": "",
            "match": "",
            "confirm": True,
            "not_before": "2026-11-05",
        }
        tint = {
            "id": "window-tint",
            "name": "Window tinting",
            "amount_cents": 50000,
            "merchant": "",
            "match": "",
            "confirm": True,
            "not_before": "2026-11-05",
        }
        closer_tax = _t(
            id="taxish",
            date="2026-11-05",
            name="FRANCHISE TAX",
            merchant_name="FRANCHISE TAX",
            amount_cents=46000,
        )
        closer_tint = _t(
            id="tintish",
            date="2026-11-05",
            name="TINT SHOP",
            merchant_name="TINT SHOP",
            amount_cents=51000,
        )
        asks = proposed_buy_queue_asks([tax, tint], [closer_tax, closer_tint])
        self.assertEqual(
            sorted((a["id"], a["txn_id"]) for a in asks),
            [("expected-tax", "taxish"), ("window-tint", "tintish")],
        )
        one = proposed_buy_queue_asks([tax, tint], [closer_tax])
        self.assertEqual([a["id"] for a in one], ["expected-tax"])

    def test_apply_drops_pulled(self):
        left = apply_buy_queue_pulls(QUEUE, [{"id": "honda-oil"}])
        self.assertEqual([r["id"] for r in left], ["us-mobile-annual", "supergrok-annual"])


class TestPersist(unittest.TestCase):
    def test_persist_writes_config_and_log(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = {"buy_queue": list(QUEUE), "hardcap_cents": 105000}
            with (
                patch("budget_bot.buy_queue.state_dir", lambda: root),
                patch("budget_bot.config.state_dir", lambda: root),
                patch("budget_bot.config.config_path", lambda: root / "config.json"),
            ):
                pulls = persist_buy_queue_pulls(cfg, [_t()])
                self.assertEqual([p["id"] for p in pulls], ["honda-oil"])
                saved = json.loads((root / "config.json").read_text())
                self.assertEqual(
                    [r["id"] for r in saved["buy_queue"]],
                    ["us-mobile-annual", "supergrok-annual"],
                )
                log = (root / "buy_queue_pulled.jsonl").read_text().strip().splitlines()
                self.assertEqual(len(log), 1)
                self.assertEqual(json.loads(log[0])["id"], "honda-oil")

    def test_durable_claim_blocks_repeated_and_pending_to_posted_with_tax(self):
        from budget_bot.plaid_sync import plaid_txn_to_hermes

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = {
                "buy_queue": [
                    {
                        "id": "honda-oil-1",
                        "name": "Honda oil 1",
                        "amount_cents": 10000,
                        "match": r"HONDA",
                    }
                ]
            }
            (root / "config.json").write_text(json.dumps(cfg))
            with (
                patch("budget_bot.buy_queue.state_dir", lambda: root),
                patch("budget_bot.config.state_dir", lambda: root),
                patch("budget_bot.config.config_path", lambda: root / "config.json"),
            ):
                pend = plaid_txn_to_hermes(
                    {
                        "transaction_id": "pend-1",
                        "date": "2026-09-23",
                        "amount": 100.00,
                        "name": "HONDA DEALER",
                        "merchant_name": "HONDA DEALER",
                        "pending": True,
                    },
                    institution="cu",
                )
                assert pend is not None
                self.assertEqual(persist_buy_queue_pulls(cfg, [pend]), [])

                posted_with_tax = plaid_txn_to_hermes(
                    {
                        "transaction_id": "post-2",
                        "pending_transaction_id": "pend-1",
                        "date": "2026-09-24",
                        "amount": 108.50,
                        "name": "HONDA DEALER",
                        "merchant_name": "HONDA DEALER",
                        "pending": False,
                    },
                    institution="cu",
                )
                assert posted_with_tax is not None
                self.assertEqual(posted_with_tax.pending_transaction_id, "plaid-pend-1")
                pulls1 = persist_buy_queue_pulls(cfg, [posted_with_tax])
                self.assertEqual([p["id"] for p in pulls1], ["honda-oil-1"])

                # Second row added later must NOT claim the same purchase (posted or pending alias)
                cfg2 = {
                    "buy_queue": [
                        {
                            "id": "honda-oil-2",
                            "name": "Honda oil 2",
                            "amount_cents": 10500,
                            "match": r"HONDA",
                        }
                    ]
                }
                (root / "config.json").write_text(json.dumps(cfg2))
                self.assertEqual(persist_buy_queue_pulls(cfg2, [posted_with_tax]), [])
                pend_as_posted = Transaction.from_dict(
                    {**pend.to_dict(), "pending": False}
                )
                self.assertEqual(persist_buy_queue_pulls(cfg2, [pend_as_posted]), [])

    def test_concurrent_persist_buy_queue_pulls_is_exclusive(self):
        import threading

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = {"buy_queue": list(QUEUE), "hardcap_cents": 105000}
            (root / "config.json").write_text(json.dumps(cfg))
            results = []
            barrier = threading.Barrier(4)

            def worker():
                local_cfg = {"buy_queue": list(QUEUE), "hardcap_cents": 105000}
                barrier.wait()
                res = persist_buy_queue_pulls(local_cfg, [_t()])
                results.append([p["id"] for p in res])

            with (
                patch("budget_bot.buy_queue.state_dir", lambda: root),
                patch("budget_bot.config.state_dir", lambda: root),
                patch("budget_bot.config.config_path", lambda: root / "config.json"),
            ):
                threads = [threading.Thread(target=worker) for _ in range(4)]
                for th in threads:
                    th.start()
                for th in threads:
                    th.join(timeout=5)

            non_empty = [r for r in results if r]
            self.assertEqual(non_empty, [["honda-oil"]])
            log = (root / "buy_queue_pulled.jsonl").read_text().strip().splitlines()
            self.assertEqual(len(log), 1)

    def test_rejection_blocks_same_purchase_across_pending_to_posted_but_allows_other_txn(self):
        from budget_bot.buy_queue import load_buy_queue_claims, record_buy_queue_rejection

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            row = {
                "id": "tint",
                "name": "Window tinting",
                "amount_cents": 50000,
                "merchant": "",
                "match": "",
                "confirm": True,
                "not_before": "2026-11-05",
            }
            t_post = Transaction(
                id="plaid-post-1",
                pending_transaction_id="plaid-pend-1",
                date="2026-11-06",
                amount_cents=51000,
                name="SOME SHOP",
                merchant_name="SOME SHOP",
            )
            t_other = Transaction(
                id="plaid-post-2",
                date="2026-11-07",
                amount_cents=50500,
                name="TINT SHOP",
                merchant_name="TINT SHOP",
            )
            with patch("budget_bot.buy_queue.state_dir", lambda: root):
                record_buy_queue_rejection(row_id="tint", txn_id="plaid-pend-1")
                claims = load_buy_queue_claims()
                asks = proposed_buy_queue_asks([row], [t_post, t_other], claims=claims)
                self.assertEqual([(a["id"], a["txn_id"]) for a in asks], [("tint", "plaid-post-2")])


if __name__ == "__main__":
    unittest.main()

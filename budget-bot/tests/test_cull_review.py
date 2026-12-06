"""Tests for monthly spend cull review (synthetic fixtures only)."""

import io
import json
import unittest
from datetime import date
from unittest import mock

from budget_bot import cull_review
from budget_bot.cull_review import build_cull_summary, cull_review_event, llm_cull_suggestions
from budget_bot.models import Transaction


def _tx(tid: str, dt: str, cents: int, merch: str, cat: str = "Dining") -> Transaction:
    return Transaction(id=tid, date=dt, amount_cents=cents, name=merch, merchant_name=merch, category=cat)


class TestCullReview(unittest.TestCase):
    def test_default_model_is_neon(self):
        self.assertEqual(cull_review._DEFAULT_MODEL, "google/gemini-4-neon")

    def test_cull_summary_and_actionable_event(self):
        txns = [
            _tx("1", "2026-10-02", 40000, "Auto Shop", "Car"),
            _tx("2", "2026-10-08", 10000, "Gas Station", "Car"),
            _tx("3", "2026-10-05", 100000, "Landlord", "Rent"),
            _tx("4", "2026-10-12", 50000, "Market", "Groceries"),
        ]
        cfg = {"bills": [{"name": "Landlord", "match": "landlord"}]}
        summary = build_cull_summary(txns, cfg["bills"], date(2026, 11, 5))
        self.assertEqual(summary["target_ym"], "2026-10")
        self.assertEqual(summary["prev_ym"], "2026-09")
        cats = {c["category"]: c for c in summary["categories"]}
        self.assertEqual(cats["Car"]["pct"], 25.0)

        ev = cull_review_event(txns, cfg, as_of=date(2026, 11, 5), use_llm=False)
        self.assertIsNotNone(ev)
        assert ev is not None
        self.assertEqual(ev.kind, "cull_review")
        self.assertEqual(ev.key, "cull_review|2026-10")
        self.assertIn("Car took 25% of total spend", ev.body)
        self.assertIn("Category shares (>=5%):", ev.body)

    def test_quiet_month_skips_email(self):
        txns = [
            _tx("1", "2026-10-05", 200000, "Landlord", "Rent"),
            _tx("2", "2026-10-10", 40000, "Market", "Groceries"),
            _tx("3", "2026-10-12", 4500, "Transit Pass", "Transit"),
            _tx("4", "2026-09-12", 4500, "Transit Pass", "Transit"),
        ]
        cfg = {"bills": [{"name": "Landlord", "match": "landlord"}]}
        ev = cull_review_event(txns, cfg, as_of=date(2026, 11, 5), use_llm=False)
        self.assertIsNone(ev)

    def test_llm_none_skips_email(self):
        txns = [
            _tx("1", "2026-10-05", 200000, "Landlord", "Rent"),
            _tx("2", "2026-10-12", 50000, "Auto Shop", "Car"),
        ]
        summary = build_cull_summary(txns, [], date(2026, 11, 5))
        fake_resp = json.dumps({"choices": [{"message": {"content": "NONE"}}]}).encode("utf-8")

        class _FakeHTTPResp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with mock.patch.object(cull_review, "_read_openrouter_key", return_value="test-key"):
            with mock.patch(
                "urllib.request.urlopen",
                side_effect=lambda *a, **kw: _FakeHTTPResp(fake_resp),
            ):
                suggestions, _ = llm_cull_suggestions(summary)
                self.assertEqual(suggestions, [])
                ev = cull_review_event(txns, {}, as_of=date(2026, 11, 5), use_llm=True)
                self.assertIsNone(ev)


if __name__ == "__main__":
    unittest.main()

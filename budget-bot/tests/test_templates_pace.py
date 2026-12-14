#!/usr/bin/env python3
"""Pace push copy — days ahead + committed vs allotted; no merchants."""

from __future__ import annotations

import sys
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from budget_bot.rules import BudgetSnapshot
from budget_bot.templates import (
    anomaly_body,
    anomaly_subject,
    budget_status_text,
    cash_vs_bills_line,
    days_over_cap,
    eom_leftover_body,
    eom_leftover_subject,
    hardcap_body,
    hardcap_subject,
    money_dollars,
    pace_body,
    pace_subject,
    pertinent_txn_line,
)


class TestPaceCopy(unittest.TestCase):
    def _snap(self) -> BudgetSnapshot:
        # Aug 16 / 31 · committed $632 · allotted ~$516 → ~4 days ahead
        return BudgetSnapshot(
            as_of=date(2026, 8, 16),
            period_start=date(2026, 8, 1),
            period_end=date(2026, 8, 31),
            days_in_period=31,
            days_elapsed=16,
            hardcap_cents=100_000,
            spend_to_date=59_762,
            remaining_cents=40_238,
            pct=0.5976,
            pace_ratio=1.2237,
            safe_to_spend_cents=36_839,
            risk="warn",
            bills_reserved_cents=3399,
            committed_cents=63_161,
            days_off_pace=3.58,
        )

    def test_money_dollars_rounds(self):
        self.assertEqual(money_dollars(24_856), "$249")
        self.assertEqual(money_dollars(22_580), "$226")

    def test_subject_days(self):
        self.assertEqual(pace_subject(self._snap()), "Budget Bot: 4 days ahead of pace")

    def test_body_days_only_no_merchant(self):
        body = pace_body(self._snap(), merchants=["Cafe Nero"])
        self.assertEqual(body, "4 days ahead of pace.\n")
        self.assertNotIn("Pertinent", body)
        self.assertNotIn("Cafe Nero", body)
        self.assertNotIn("% above", body)
        self.assertNotIn("Hardcap", body)
        self.assertNotIn("bills", body)
        self.assertNotIn("allotted", body)
        self.assertNotIn("Committed", body)

    def test_body_no_merchant_when_unknown(self):
        body = pace_body(self._snap())
        self.assertEqual(body, "4 days ahead of pace.\n")
        self.assertNotIn("Committed", body)
        self.assertNotIn("allotted", body)
        self.assertNotIn("Pertinent txn", body)

    def test_pushover_pace_body_includes_discretionary_line(self):
        snap = self._snap()
        snap.days_off_pace = 43.0
        snap.discretionary_days_off_pace = 22.0
        self.assertEqual(
            pace_body(snap),
            "43 days ahead of pace.\nDiscretionary: 22 days ahead of pace.\n",
        )
        self.assertEqual(hardcap_body(snap, True), pace_body(snap))

    def test_pertinent_collapses_duplicate_names(self):
        self.assertEqual(
            pertinent_txn_line(["MasterMoney"] * 10),
            "Pertinent txn: MasterMoney.",
        )
        self.assertEqual(
            pertinent_txn_line(["Cafe", "iHerb", "Cafe"]),
            "Pertinent txns: Cafe, iHerb.",
        )

    def test_soft_subject_near_pace(self):
        self.assertEqual(pace_subject(self._snap(), soft=True), "Budget Bot: near pace")

    def test_soft_body_matches_firm_shape(self):
        body = pace_body(self._snap(), merchants=["Cafe Nero"], soft=True)
        self.assertEqual(
            body,
            "Spend pace is near allotted. "
            "Committed $632 versus $516 allotted.\n",
        )
        self.assertNotIn("Pertinent", body)
        self.assertNotIn("Cafe Nero", body)
        self.assertNotIn("Hardcap", body)
        self.assertNotIn("Safe-to-spend", body)
        self.assertNotIn("pro-rate", body)

    def test_hardcap_warn_reuses_soft_pace(self):
        self.assertEqual(hardcap_subject(False), "Budget Bot: near pace")
        body = hardcap_body(self._snap(), False, merchants=["Cafe Nero"])
        self.assertEqual(
            body,
            "Spend pace is near allotted. "
            "Committed $632 versus $516 allotted.\n",
        )
        self.assertNotIn("Cafe Nero", body)

    def test_days_over_cap_example_210(self):
        # $210 over $1k in 31d → 6.51 ≈ 7; independent of day-of-month
        d = days_over_cap(121_000, 100_000, 31)
        self.assertAlmostEqual(d, 6.51, places=2)

    def test_hardcap_breach_plain_english(self):
        self.assertEqual(hardcap_subject(True), "Budget Bot: over the monthly cap")
        snap = self._snap()
        snap.spend_to_date = 112_000
        snap.pct = 1.12
        body = hardcap_body(snap, True, merchants=["Big"])
        # days_off_pace 3.58 → 4. Crossing the cap does not switch the count.
        self.assertEqual(body, "4 days ahead of pace.\n")
        self.assertEqual(body, pace_body(snap))
        self.assertNotIn("Pertinent", body)
        self.assertNotIn("Big", body)
        self.assertNotIn("Hardcap", body)
        self.assertNotIn("Safe-to-spend", body)
        self.assertNotIn("versus", body)
        self.assertNotIn("%", body)

    def test_hardcap_breach_stays_on_pace(self):
        # Day 28/31, $1,210 spend: pace 9.5 → 10. Overage would have said 7.
        snap = self._snap()
        snap.as_of = date(2026, 8, 28)
        snap.days_elapsed = 28
        snap.spend_to_date = 121_000
        snap.committed_cents = 121_000
        snap.pct = 1.21
        snap.days_off_pace = 9.5
        snap.risk = "breach"
        body = hardcap_body(snap, True)
        self.assertEqual(body, "10 days ahead of pace.\n")
        self.assertNotIn("7 day", body)
        self.assertNotIn("%", body)
        self.assertNotIn("versus", body)

    def test_leftover_plain_english(self):
        self.assertEqual(eom_leftover_subject(24_856), "Budget Bot: you saved $249")
        body = eom_leftover_body(self._snap(), 24_856, pending_spend_count=2)
        self.assertEqual(
            body,
            "August leftover is $249 saved, well done!\n",
        )
        self.assertNotIn("Wooo", body)
        self.assertNotIn("🎉", body)

    def test_anomaly_plain_english(self):
        self.assertEqual(
            anomaly_subject("Dining Out", 14_845),
            "Budget Bot: unusual Dining Out $148",
        )
        body = anomaly_body("Dining Out", 14_845, 6_200)
        self.assertEqual(
            body,
            "Unusual Dining Out spend. $148 this month, vs $62 last month.\n",
        )
        self.assertNotIn("Intentional?", body)
        self.assertNotIn("×", body)
        self.assertNotIn(" · ", body)

    def test_budget_status_is_rolling_pace_only(self):
        cal = self._snap()
        cal.days_off_pace = -2.0
        roll = self._snap()
        roll.period_kind = "rolling_30d"
        roll.days_off_pace = 19.0
        text = budget_status_text(cal, roll)
        self.assertEqual(text, "19 days ahead of pace")
        self.assertNotIn("under", text)
        self.assertNotIn("Overall", text)

    def test_budget_status_rolling_two_days(self):
        cal = self._snap()
        cal.days_off_pace = -1.0
        roll = self._snap()
        roll.days_off_pace = 2.0
        text = budget_status_text(cal, roll)
        self.assertEqual(text, "2 days ahead of pace")

    def test_budget_status_includes_discretionary_line_when_present(self):
        cal = self._snap()
        roll = self._snap()
        roll.period_kind = "rolling_30d"
        roll.days_off_pace = 51.67
        roll.discretionary_days_off_pace = 30.88
        self.assertEqual(
            budget_status_text(cal, roll),
            "52 days ahead of pace\nDiscretionary: 31 days ahead of pace",
        )
        roll.discretionary_days_off_pace = -2.1
        self.assertEqual(
            budget_status_text(cal, roll),
            "52 days ahead of pace\nDiscretionary: 2 days under pace",
        )
        roll.discretionary_days_off_pace = 0.1
        self.assertEqual(
            budget_status_text(cal, roll),
            "52 days ahead of pace\nDiscretionary: on pace",
        )

    def test_photon_ignores_calendar_cap(self):
        cal = self._snap()
        cal.spend_to_date = 121_000
        cal.days_off_pace = 9.5
        cal.risk = "breach"
        roll = self._snap()
        roll.period_kind = "rolling_30d"
        roll.days_off_pace = 2.0
        text = budget_status_text(cal, roll)
        self.assertEqual(text, "2 days ahead of pace")
        self.assertEqual(
            hardcap_body(cal, True),
            "10 days ahead of pace.\n",
        )
        self.assertNotIn("%", text)

    def test_photon_under_and_on_pace(self):
        cal = self._snap()
        roll = self._snap()
        roll.days_off_pace = -2.0
        self.assertEqual(
            budget_status_text(cal, roll),
            "2 days under pace",
        )
        roll.days_off_pace = 0.2
        self.assertEqual(budget_status_text(cal, roll), "On pace")
        roll.days_off_pace = 1.0
        self.assertEqual(
            budget_status_text(cal, roll),
            "1 day ahead of pace",
        )

    def test_cash_vs_bills_silent_when_no_bills(self):
        self.assertEqual(cash_vs_bills_line(8_400, 0), "")
        self.assertEqual(cash_vs_bills_line(None, 7_200), "")
        cal = self._snap()
        roll = self._snap()
        roll.period_kind = "rolling_30d"
        text = budget_status_text(cal, roll, cash_cents=8_400, upcoming_bills_cents=0)
        self.assertNotIn("\n", text)
        self.assertNotIn("cash", text)

    def test_cash_vs_bills_terse_ops(self):
        self.assertEqual(cash_vs_bills_line(8_400, 7_200), "$84 cash > $72 bills")
        self.assertEqual(cash_vs_bills_line(5_000, 7_200), "$50 cash < $72 bills")
        self.assertEqual(cash_vs_bills_line(7_200, 7_200), "$72 cash = $72 bills")
        cal = self._snap()
        roll = self._snap()
        roll.period_kind = "rolling_30d"
        text = budget_status_text(
            cal, roll, cash_cents=8_400, upcoming_bills_cents=7_200
        )
        self.assertTrue(text.endswith("$84 cash > $72 bills"))

    def test_cash_piles_labeled_lines(self):
        cal = self._snap()
        roll = self._snap()
        roll.period_kind = "rolling_30d"
        text = budget_status_text(
            cal,
            roll,
            cash_piles=[("NorCal", 5_000, 7_200), ("Alliant", 8_400, 7_200)],
        )
        self.assertIn("NorCal: $50 cash < $72 bills", text)
        self.assertIn("Alliant: $84 cash > $72 bills", text)


if __name__ == "__main__":
    unittest.main()

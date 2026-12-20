"""Tests for non-carrying rolling-average gas smoothing pre-deduction."""

from __future__ import annotations

import unittest
from datetime import date

from budget_bot.models import Transaction
from budget_bot.rules import (
    effective_reserve_monthly_cents,
    evaluate_reserves,
    evaluate_budget,
    reserve_spend_offset_cents,
    safe_to_spend_cents,
)


def _tx(tx_id: str, ymd: str, amount_cents: int, category: str = "Gas", name: str = "Fuel Station") -> Transaction:
    return Transaction(
        id=tx_id,
        date=ymd,
        name=name,
        merchant_name=name,
        category=category,
        amount_cents=amount_cents,
        pending=False,
        transfer=False,
        account_id="acct1",
        institution="bank",
    )


GAS_RESERVE = {
    "id": "gas",
    "name": "Gas",
    "category_match": r"^\s*(?:gas|fuel)\b",
    "rolling_avg_months": 3,
    "carryover": False,
}


class TestGasSmoothing(unittest.TestCase):
    def test_rolling_3mo_avg_uses_three_completed_months(self):
        txns = [
            _tx("g1", "2026-09-10", 12000),  # $120 in Sep
            _tx("g2", "2026-10-15", 9000),   # $90 in Oct
            _tx("g3", "2026-11-20", 15000),  # $150 in Nov
            _tx("g4", "2026-12-05", 50000),  # current month — excluded from rolling avg
            _tx("o1", "2026-10-12", 40000, category="Groceries", name="Market"),
        ]
        # (120 + 90 + 150) / 3 = $120.00
        self.assertEqual(effective_reserve_monthly_cents(GAS_RESERVE, txns, date(2026, 12, 19)), 12000)

    def test_prededuction_no_double_counting_and_overage(self):
        history = [
            _tx("g1", "2026-09-10", 12000),
            _tx("g2", "2026-10-15", 12000),
            _tx("g3", "2026-11-20", 12000),
        ]
        as_of = date(2026, 12, 15)
        hardcap = 100000  # $1000

        # Before any gas spend in Dec: full $120 pre-deducted -> $880 safe to spend.
        sts_before = safe_to_spend_cents(
            hardcap, 0, txns=history, as_of=as_of, reserves=[GAS_RESERVE]
        )
        self.assertEqual(sts_before, 88000)

        # After $45 gas fill in Dec: spend=4500, month_remaining=7500 -> still $880 (zero double-count).
        txns_mid = history + [_tx("g4", "2026-12-05", 4500)]
        sts_mid = safe_to_spend_cents(
            hardcap, 4500, txns=txns_mid, as_of=as_of, reserves=[GAS_RESERVE]
        )
        self.assertEqual(sts_mid, 88000)

        # After $150 total gas in Dec ($30 above avg): month_remaining=0 -> $850 safe to spend.
        txns_over = txns_mid + [_tx("g5", "2026-12-12", 10500)]
        sts_over = safe_to_spend_cents(
            hardcap, 15000, txns=txns_over, as_of=as_of, reserves=[GAS_RESERVE]
        )
        self.assertEqual(sts_over, 85000)

    def test_dropping_spend_never_builds_credit_balance(self):
        # Gas drops steadily: Sep $150 -> Oct $90 -> Nov $30 -> Dec $0
        txns = [
            _tx("g1", "2026-09-10", 15000),
            _tx("g2", "2026-10-10", 9000),
            _tx("g3", "2026-11-10", 3000),
        ]
        # In Dec: rolling avg = (150 + 90 + 30) / 3 = $90; zero prior carryover credit.
        res_dec = evaluate_reserves([GAS_RESERVE], txns, date(2026, 12, 20))[0]
        self.assertEqual(res_dec["monthly_cents"], 9000)
        self.assertEqual(res_dec["drawn_prior_cents"], 0)
        self.assertEqual(res_dec["month_remaining_cents"], 9000)
        self.assertEqual(res_dec["balance_cents"], 9000)
        self.assertFalse(res_dec["carryover"])

        # In Jan (after $0 in Dec): rolling avg drops to (90 + 30 + 0) / 3 = $40; still zero carryover.
        res_jan = evaluate_reserves([GAS_RESERVE], txns, date(2027, 1, 10))[0]
        self.assertEqual(res_jan["monthly_cents"], 4000)
        self.assertEqual(res_jan["accrued_cents"], 4000)
        self.assertEqual(res_jan["balance_cents"], 4000)
        self.assertEqual(
            reserve_spend_offset_cents([GAS_RESERVE], txns, date(2027, 1, 1), date(2027, 1, 31), date(2027, 1, 10)),
            0,
        )

    def test_evaluate_period_smooths_discretionary_pace(self):
        txns = [
            _tx("g1", "2026-09-10", 12000),
            _tx("g2", "2026-10-10", 12000),
            _tx("g3", "2026-11-10", 12000),
            _tx("g4", "2026-12-02", 8000),  # early-month fill
        ]
        cfg = {
            "hardcap_cents": 100000,
            "period_kind": "calendar",
            "reserves": [GAS_RESERVE],
        }
        snap = evaluate_budget(txns, cfg, as_of=date(2026, 12, 5))
        # Discretionary pace replaces the $80 lump with 5/31 of $120 (~$19.35), so it's lower than headline.
        self.assertIsNotNone(snap.discretionary_days_off_pace)
        self.assertLess(snap.discretionary_days_off_pace, snap.days_off_pace)
        self.assertEqual(snap.reserves_reserved_cents, 4000)  # $120 - $80

    def test_rolling_30d_deducts_only_upcoming_week_share(self):
        history = [
            _tx("g1", "2026-09-10", 12000),
            _tx("g2", "2026-10-15", 12000),
            _tx("g3", "2026-11-20", 12000),
        ]
        as_of = date(2026, 12, 15)
        window_end = date(2026, 12, 22)  # 7 future days
        hardcap = 100000
        expected_deduction = int(round(12000 * 7 / 31))  # 2710 ($27.10)

        sts_before = safe_to_spend_cents(
            hardcap,
            0,
            txns=history,
            as_of=as_of,
            period_kind="rolling_30d",
            window_end=window_end,
            reserves=[GAS_RESERVE],
        )
        self.assertEqual(sts_before, hardcap - expected_deduction)

        # Even after a gas fill earlier in the month, upcoming-week share stays $27.10.
        txns_mid = history + [_tx("g4", "2026-12-05", 5000)]
        sts_mid = safe_to_spend_cents(
            hardcap,
            5000,
            txns=txns_mid,
            as_of=as_of,
            period_kind="rolling_30d",
            window_end=window_end,
            reserves=[GAS_RESERVE],
        )
        self.assertEqual(sts_mid, hardcap - 5000 - expected_deduction)

    def test_reserve_asks_skips_ephemeral_rolling_gas(self):
        from budget_bot.reserve_asks import detect_reserve_updates_and_asks

        txns = [
            _tx("g1", "2026-09-10", 12000),
            _tx("g2", "2026-10-15", 12000),
            _tx("g3", "2026-11-20", 12000),
        ]
        res = detect_reserve_updates_and_asks({"reserves": [GAS_RESERVE]}, txns, as_of=date(2026, 12, 20))
        self.assertEqual(res["asks"], [])
        self.assertEqual(res["updates"], [])


if __name__ == "__main__":
    unittest.main()

"""Tests for morning Photon recovery coaching."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from budget_bot.models import Transaction
from budget_bot.recovery import (
    FORMAT_COUNT,
    discretionary_streak_and_week,
    format_recovery_message,
    run_recovery_coach,
)


class TestRecoveryCoach(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self._old_env = os.environ.get("BUDGET_BOT_STATE")
        os.environ["BUDGET_BOT_STATE"] = self.tmp.name

    def tearDown(self) -> None:
        if self._old_env is None:
            os.environ.pop("BUDGET_BOT_STATE", None)
        else:
            os.environ["BUDGET_BOT_STATE"] = self._old_env
        self.tmp.cleanup()

    def test_streak_and_week_excludes_essentials_bills_and_reserves(self) -> None:
        cfg = {
            "exclude_pending": True,
            "bills": [
                {"name": "CSAA", "amount_cents": 7009, "match": r"CSAA", "day_of_month": 5}
            ],
            "reserves": [
                {
                    "id": "car-maintenance",
                    "monthly_cents": 12500,
                    "match": r"(?i)auto\s*repair",
                    "start_month": "2026-12",
                }
            ],
        }
        txns = [
            Transaction(id="e1", date="2026-12-10", amount_cents=5000, name="eBay", category="Shopping"),
            # Essentials, bills, and reserves on Dec 11-12 do NOT break the clean streak
            Transaction(id="g1", date="2026-12-11", amount_cents=4500, name="Costco Gas", category="Gas"),
            Transaction(id="b1", date="2026-12-11", amount_cents=7009, name="CSAA Insurance", category="Misc / Other"),
            Transaction(id="r1", date="2026-12-12", amount_cents=35000, name="Yao Auto Repair", category="Misc / Other"),
        ]
        streak, week = discretionary_streak_and_week(txns, cfg, date(2026, 12, 13))
        self.assertEqual(streak, 2)  # Dec 11 + Dec 12 clean
        self.assertEqual(week, 5000)

    def test_formats_rotate_with_distinct_copy(self) -> None:
        msgs = [
            format_recovery_message(
                format_idx=i,
                disc_days=12,
                head_days=25,
                clean_streak=3,
                week_disc_cents=4500,
                prev_disc_days=14,
            )
            for i in range(FORMAT_COUNT)
        ]
        self.assertEqual(len(set(msgs)), FORMAT_COUNT)
        self.assertIn("Tighten your belt for 5 days", msgs[0])
        self.assertIn("Hold off on discretionary spend for now", msgs[1])
        self.assertIn("Day 3 clean discretionary streak", msgs[2])
        self.assertIn("Down 2d since yesterday.", msgs[2])

    def test_silent_when_discretionary_on_pace_and_dedups_when_over(self) -> None:
        cfg_ok = {
            "hardcap_cents": 124_000,
            "bills": [],
            "reserves": [
                {"id": "car", "monthly_cents": 12400, "match": r"AUTOZONE", "start_month": "2026-12"}
            ],
        }
        # Only car shock -> discretionary is under pace -> silent!
        shock_only = [
            Transaction(id="c1", date="2026-12-10", amount_cents=120_000, name="AutoZone", category="Transportation")
        ]
        with (
            patch("budget_bot.recovery.load_config", return_value=cfg_ok),
            patch("budget_bot.recovery.load_txns", return_value=shock_only),
            patch("budget_bot.photon_asks.send_photon_text") as send,
        ):
            res = run_recovery_coach(as_of=date(2026, 12, 13))
        self.assertEqual(res["status"], "silent_on_pace")
        send.assert_not_called()

        # Over discretionary pace -> sends once, rotates format next day, dedups same day
        over = [
            Transaction(id="s1", date="2026-12-10", amount_cents=120_000, name="eBay", category="Shopping")
        ]
        with (
            patch("budget_bot.recovery.load_config", return_value=cfg_ok),
            patch("budget_bot.recovery.load_txns", return_value=over),
            patch("budget_bot.photon_asks.send_photon_text", return_value=(True, "ok")) as send,
        ):
            r1 = run_recovery_coach(as_of=date(2026, 12, 13))
            r1_dup = run_recovery_coach(as_of=date(2026, 12, 13))
            r2 = run_recovery_coach(as_of=date(2026, 12, 14))
        self.assertEqual(r1["status"], "sent")
        self.assertEqual(r1["format_idx"], 0)
        self.assertEqual(r1_dup["status"], "skipped_dedup")
        self.assertEqual(r2["status"], "sent")
        self.assertEqual(r2["format_idx"], 1)
        self.assertNotEqual(r1["message"], r2["message"])
        self.assertEqual(send.call_count, 2)

        # Crossing back to <=0d sends ONE celebration win, then stays silent
        with (
            patch("budget_bot.recovery.load_config", return_value=cfg_ok),
            patch("budget_bot.recovery.load_txns", return_value=shock_only),
            patch("budget_bot.photon_asks.send_photon_text", return_value=(True, "ok")) as send_win,
        ):
            r_win = run_recovery_coach(as_of=date(2026, 12, 15))
            r_quiet = run_recovery_coach(as_of=date(2026, 12, 16))
        self.assertEqual(r_win["status"], "sent_cleared")
        self.assertIn("Back on pace", r_win["message"])
        self.assertEqual(r_quiet["status"], "silent_on_pace")
        self.assertEqual(send_win.call_count, 1)


if __name__ == "__main__":
    unittest.main()

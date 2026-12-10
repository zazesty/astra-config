"""Tests for CalFresh IRT email-only alert."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from budget_bot.config import DEFAULT_CONFIG
from budget_bot.models import Transaction
from budget_bot.notify import EMAIL_KINDS, PUSH_KINDS, send_alerts
from budget_bot.rules import detect_calfresh_irt


def _tx(
    tid: str,
    ymd: str,
    amount_cents: int,
    name: str,
    *,
    institution: str = "alliant-credit-union",
    transfer: bool = False,
    excluded: bool = False,
    pending: bool = False,
) -> Transaction:
    return Transaction(
        id=tid,
        date=ymd,
        amount_cents=amount_cents,
        name=name,
        merchant_name=name,
        institution=institution,
        transfer=transfer,
        excluded=excluded,
        pending=pending,
    )


class TestCalFreshIRT(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._env = mock.patch.dict(os.environ, {"BUDGET_BOT_STATE": self._tmp.name})
        self._env.start()
        self.addCleanup(self._env.stop)
        self.cfg = dict(DEFAULT_CONFIG)

    def test_under_limit_no_alert(self) -> None:
        txns = [
            _tx("t1", "2026-12-05", -90_000, "Payment from BRIAN ROHSENOW", institution="paypal"),
            _tx("t2", "2026-12-08", -82_900, "Venmo"),
        ]
        # Exactly $1,729.00 -> not strictly over
        self.assertEqual(detect_calfresh_irt(txns, self.cfg, as_of=date(2026, 12, 9)), [])

    def test_over_limit_fires_with_phone_and_deadline(self) -> None:
        txns = [
            _tx("t1", "2026-12-05", -100_000, "Payment from BRIAN ROHSENOW", institution="paypal"),
            _tx("t2", "2026-12-08", -80_000, "Deposit Online Banking Mobile Deposit"),
            # Transfers, refunds, dividends, and prior month must be ignored
            _tx("t3", "2026-12-06", -100_000, "Deposit Ach Paypal Type: Transfer", transfer=True),
            _tx("t4", "2026-12-07", -50_000, "Withdrawal Adjustment Credit Voucher Refund"),
            _tx("t5", "2026-12-07", -420, "Deposit Dividend Annual Percentage Yield"),
            _tx("t6", "2026-11-20", -500_000, "Prior month deposit"),
        ]
        alerts = detect_calfresh_irt(txns, self.cfg, as_of=date(2026, 12, 9))
        self.assertEqual(len(alerts), 1)
        ev = alerts[0]
        self.assertEqual(ev.kind, "calfresh_irt")
        self.assertEqual(ev.key, "calfresh_irt|2026-12")
        self.assertIn("$1,800.00", ev.subject)
        self.assertIn("(866) 663-3225", ev.body)
        self.assertIn("https://benefitscal.com", ev.body)
        self.assertIn("January 10, 2027", ev.body)
        self.assertIn("BRIAN ROHSENOW", ev.body)
        self.assertNotIn("Prior month", ev.body)

    def test_routes_email_only_never_pushover(self) -> None:
        self.assertNotIn("calfresh_irt", PUSH_KINDS)
        self.assertIn("calfresh_irt", EMAIL_KINDS)
        txns = [_tx("t1", "2026-12-05", -200_000, "Payroll Deposit")]
        alerts = detect_calfresh_irt(txns, self.cfg, as_of=date(2026, 12, 9))
        fake_email = Path(self._tmp.name) / "fake-email.sh"
        fake_email.write_text("#!/bin/sh\nexit 0\n")
        fake_email.chmod(0o755)
        with (
            mock.patch("budget_bot.notify.notify_email_script", return_value=fake_email),
            mock.patch("budget_bot.notify.notify_push_script") as push_mock,
        ):
            res = send_alerts(alerts, dry_run=False, channel="auto")
            self.assertEqual(res[0]["status"], "sent")
            push_mock.assert_not_called()
            # Second call in same month deduplicates
            res2 = send_alerts(alerts, dry_run=False, channel="auto")
            self.assertEqual(res2[0]["status"], "skipped_dedup")


if __name__ == "__main__":
    unittest.main()

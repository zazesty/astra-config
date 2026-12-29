"""Unit tests for reserve_asks (iHerb schedule_or_ttm, Taxes tax_year + Photon y/n)."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

from budget_bot.models import Transaction
from budget_bot.photon_asks import enqueue_photon_ask, resolve_photon_ask
from budget_bot.reserve_asks import (
    detect_reserve_adjust_asks,
    detect_tax_year_asks,
    scheduled_monthly_for_reserve,
)


class ReserveAsksTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_env = os.environ.get("BUDGET_BOT_STATE")
        os.environ["BUDGET_BOT_STATE"] = self._tmp.name
        self.state = Path(self._tmp.name)

    def tearDown(self) -> None:
        if self._old_env is None:
            os.environ.pop("BUDGET_BOT_STATE", None)
        else:
            os.environ["BUDGET_BOT_STATE"] = self._old_env
        self._tmp.cleanup()

    def _write_cfg(self, cfg: dict) -> None:
        (self.state / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    def test_iherb_schedule_or_ttm_uses_greater(self) -> None:
        iherb = {
            "id": "iherb",
            "name": "iHerb",
            "match": r"(?i)\biherb\b",
            "monthly_cents": 8895,
            "start_month": "2026-12",
            "auto_ask": "schedule_or_ttm",
        }
        bills = [
            {"name": "iHerb 2mo", "cash_only": True, "amount_cents": 6665, "interval_months": 2, "match": r"(?i)\biherb\b"},
            {"name": "iHerb 3mo", "cash_only": True, "amount_cents": 5135, "interval_months": 3, "match": r"(?i)\biherb\b"},
            {"name": "iHerb 4mo (Jan)", "cash_only": True, "amount_cents": 6050, "interval_months": 4, "match": r"(?i)\biherb\b"},
            {"name": "iHerb 4mo (Mar)", "cash_only": True, "amount_cents": 5323, "interval_months": 4, "match": r"(?i)\biherb\b"},
            {"name": "iHerb 6mo", "cash_only": True, "amount_cents": 6042, "interval_months": 6, "match": r"(?i)\biherb\b"},
        ]
        self.assertEqual(scheduled_monthly_for_reserve(iherb, bills), 8894)

        cfg = {"bills": bills, "reserves": [iherb]}
        # Lower TTM ($60/mo) stays at scheduled floor ($88.94) -> no drift ask.
        low_txns = [
            Transaction(id=f"ih-{m}", date=f"2026-{m:02d}-10", amount_cents=6000, name="iHerb", merchant_name="iHerb")
            for m in range(1, 13)
        ]
        self.assertEqual(detect_reserve_adjust_asks(cfg, low_txns, as_of=date(2026, 12, 9)), [])

        # Higher TTM ($120/mo > $88.95 by >15%) proposes TTM.
        high_txns = [
            Transaction(id=f"ih-h-{m}", date=f"2026-{m:02d}-05", amount_cents=12000, name="iHerb", merchant_name="iHerb")
            for m in range(1, 13)
        ]
        asks = detect_reserve_adjust_asks(cfg, high_txns, as_of=date(2026, 12, 9))
        self.assertEqual(len(asks), 1)
        self.assertEqual(asks[0]["new_cents"], 12000)
        self.assertEqual(asks[0]["basis"], "trailing 12m")

    def test_taxes_tax_year_ask_and_adjust_without_double_stacking(self) -> None:
        taxes = {
            "id": "taxes",
            "name": "Taxes (IRS/FTB)",
            "match": r"(?i)\b(internal\s*revenue\s*service|irs|ftb)\b",
            "monthly_cents": 5000,
            "start_month": "2026-01",
            "auto_ask": "tax_year",
        }
        car = {
            "id": "car-maintenance",
            "name": "Car maintenance",
            "match": r"(?i)auto\s*repair",
            "monthly_cents": 10000,
            "start_month": "2026-12",
        }
        cfg = {"bills": [], "reserves": [taxes, car]}
        self._write_cfg(cfg)

        t_apr = Transaction(id="irs-apr", date="2026-04-15", amount_cents=53200, name="IRS NAME", merchant_name="IRS")
        t_dec = Transaction(id="irs-dec", date="2026-12-02", amount_cents=84000, name="Internal Revenue Service", merchant_name="Internal Revenue Service")
        txns = [t_apr, t_dec]

        # Both untagged -> 2 tax_year asks with smart defaults (Apr -> 2025, Dec -> 2026).
        ty_asks = detect_tax_year_asks(cfg, txns, as_of=date(2026, 12, 9))
        self.assertEqual(len(ty_asks), 2)
        by_id = {a["txn_id"]: a for a in ty_asks}
        self.assertEqual(by_id["irs-apr"]["default_year"], 2025)
        self.assertEqual(by_id["irs-apr"]["alt_year"], 2026)
        self.assertEqual(by_id["irs-dec"]["default_year"], 2026)
        self.assertEqual(by_id["irs-dec"]["alt_year"], 2025)

        # Resolve both via Photon y/n asks (y on Apr -> 2025, y on Dec -> 2026).
        now = datetime(2026, 12, 9, 20, 0, tzinfo=timezone.utc)
        for a in ty_asks:
            entry = enqueue_photon_ask(
                kind="tax_year_ask",
                key=a["key"],
                item_id=a["txn_id"],
                name=a["merchant"],
                summary="tax year",
                meta=a,
                now=now,
            )
            res = resolve_photon_ask("y", code=entry["code"], now=now)
            self.assertTrue(res["ok"])

        # Now untagged asks are empty.
        self.assertEqual(detect_tax_year_asks(cfg, txns, as_of=date(2026, 12, 9)), [])

        # Reserve adjust uses latest tax year (2026: $840 / 12 = $70/mo), NOT $532+$840 combined!
        adj = detect_reserve_adjust_asks(cfg, txns, as_of=date(2026, 12, 9), now=now)
        self.assertEqual(len(adj), 1)
        self.assertEqual(adj[0]["reserve_id"], "taxes")
        self.assertEqual(adj[0]["new_cents"], 7000)

        # Reply 'y' updates config.json monthly_cents to 7000.
        entry = enqueue_photon_ask(
            kind="reserve_adjust",
            key=adj[0]["key"],
            item_id="taxes",
            name="Taxes (IRS/FTB)",
            summary="taxes adjust",
            meta=adj[0],
            now=now,
        )
        res = resolve_photon_ask("y", code=entry["code"], now=now)
        self.assertTrue(res["ok"])
        updated_cfg = json.loads((self.state / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(updated_cfg["reserves"][0]["monthly_cents"], 7000)

    def test_reserve_adjust_no_snoozes_90_days(self) -> None:
        iherb = {
            "id": "iherb",
            "name": "iHerb",
            "match": r"(?i)\biherb\b",
            "monthly_cents": 8000,
            "start_month": "2026-12",
            "auto_ask": "schedule_or_ttm",
        }
        cfg = {"bills": [], "reserves": [iherb]}
        self._write_cfg(cfg)
        txns = [
            Transaction(id=f"ih-{m}", date=f"2026-{m:02d}-10", amount_cents=12000, name="iHerb", merchant_name="iHerb")
            for m in range(1, 13)
        ]
        now = datetime(2026, 12, 9, 20, 0, tzinfo=timezone.utc)
        asks = detect_reserve_adjust_asks(cfg, txns, as_of=date(2026, 12, 9), now=now)
        self.assertEqual(len(asks), 1)
        entry = enqueue_photon_ask(
            kind="reserve_adjust",
            key=asks[0]["key"],
            item_id="iherb",
            name="iHerb",
            summary="iherb adjust",
            meta=asks[0],
            now=now,
        )
        res = resolve_photon_ask("n", code=entry["code"], now=now)
        self.assertTrue(res["ok"])
        # Snoozed now -> no ask.
        self.assertEqual(detect_reserve_adjust_asks(cfg, txns, as_of=date(2026, 12, 9), now=now), [])

    def test_dampened_ttm_default_for_car_and_glasses(self) -> None:
        from budget_bot.reserve_asks import dampened_target_cents

        # $100 current, $189 TTM -> 30% blend = $126.70, capped at +25% = $125.00
        self.assertEqual(dampened_target_cents(10000, 18918), 12500)
        # $100 current, $160 TTM -> 30% blend = $118.00 (under 25% cap)
        self.assertEqual(dampened_target_cents(10000, 16000), 11800)

        car = {
            "id": "car-maintenance",
            "name": "Car maintenance",
            "match": r"(?i)auto\s*repair|autozone",
            "monthly_cents": 10000,
            "start_month": "2026-12",
        }
        glasses = {
            "id": "glasses",
            "name": "Glasses",
            "match": r"(?i)optometr",
            "monthly_cents": 3000,
            "start_month": "2026-11",
        }
        manual_res = {
            "id": "manual-one",
            "name": "Manual",
            "match": r"(?i)autozone",
            "monthly_cents": 1000,
            "start_month": "2026-12",
            "auto_ask": "manual",
        }
        cfg = {"bills": [], "reserves": [car, glasses, manual_res]}
        txns = [
            Transaction(id="c1", date="2026-11-17", amount_cents=227020, name="AutoZone", merchant_name="AutoZone"),
            Transaction(id="g1", date="2026-04-01", amount_cents=38219, name="EYE LOVE OPTOMETRY", merchant_name="Eye Love Optometry"),
        ]
        asks = detect_reserve_adjust_asks(cfg, txns, as_of=date(2026, 12, 9))
        # Car proposes $125/mo; glasses ($30 -> $30.55) is under $1 no-op; manual is skipped.
        self.assertEqual([a["reserve_id"] for a in asks], ["car-maintenance"])
        self.assertEqual(asks[0]["new_cents"], 12500)

    def test_silent_small_drift_update_within_10_dollars_or_10_pct(self) -> None:
        from budget_bot.reserve_asks import detect_reserve_updates_and_asks, notify_reserve_asks

        glasses = {
            "id": "glasses",
            "name": "Glasses",
            "match": r"(?i)optometr",
            "monthly_cents": 3000,
            "start_month": "2026-11",
        }
        cfg = {"bills": [], "reserves": [glasses]}
        self._write_cfg(cfg)
        # $600/yr = $50/mo TTM -> 30% blend from $30 = $36/mo (+$6 <= $10 silent floor).
        txns = [
            Transaction(id="g-big", date="2026-04-01", amount_cents=60000, name="EYE LOVE OPTOMETRY", merchant_name="Eye Love Optometry"),
        ]
        split = detect_reserve_updates_and_asks(cfg, txns, as_of=date(2026, 12, 9))
        self.assertEqual(split["asks"], [])
        self.assertEqual(len(split["updates"]), 1)
        self.assertEqual(split["updates"][0]["new_cents"], 3600)

        # notify_reserve_asks(dry_run=False) applies silent update to config.json with no Photon ask.
        res = notify_reserve_asks(cfg, txns, as_of=date(2026, 12, 9), dry_run=False)
        self.assertEqual(res, [])
        updated_cfg = json.loads((self.state / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(updated_cfg["reserves"][0]["monthly_cents"], 3600)

    def test_one_ask_at_a_time_and_no_numbering(self) -> None:
        from unittest.mock import patch
        from budget_bot.reserve_asks import notify_reserve_asks

        car = {
            "id": "car-maintenance",
            "name": "Car maintenance",
            "match": r"(?i)autozone",
            "monthly_cents": 10000,
            "start_month": "2026-12",
        }
        iherb = {
            "id": "iherb",
            "name": "iHerb",
            "match": r"(?i)\biherb\b",
            "monthly_cents": 5000,
            "start_month": "2026-12",
            "auto_ask": "schedule_or_ttm",
        }
        cfg = {"bills": [], "reserves": [car, iherb]}
        self._write_cfg(cfg)
        txns = [
            Transaction(id="c1", date="2026-11-17", amount_cents=227020, name="AutoZone", merchant_name="AutoZone"),
            Transaction(id="ih1", date="2026-11-17", amount_cents=120000, name="iHerb", merchant_name="iHerb"),
        ]
        sent_bodies: list[str] = []

        def fake_send(ev, *, dry_run=True, channel=None):
            sent_bodies.append(ev.body)
            return "sent"

        with patch("budget_bot.notify.send_alert", side_effect=fake_send):
            first = notify_reserve_asks(cfg, txns, as_of=date(2026, 12, 9), dry_run=False)
            self.assertEqual(len(first), 1)
            self.assertNotIn("#", sent_bodies[0])
            self.assertIn("Reply y or n.", sent_bodies[0])
            # Second call while first is still pending sends nothing.
            second = notify_reserve_asks(cfg, txns, as_of=date(2026, 12, 9), dry_run=False)
            self.assertEqual(second, [])

    def test_yes_answer_sets_90d_cooldown_no_back_to_back_step(self) -> None:
        car = {
            "id": "car-maintenance",
            "name": "Car maintenance",
            "match": r"(?i)autozone",
            "monthly_cents": 10000,
            "start_month": "2026-12",
        }
        cfg = {"bills": [], "reserves": [car]}
        self._write_cfg(cfg)
        txns = [
            Transaction(id="c1", date="2026-11-17", amount_cents=227020, name="AutoZone", merchant_name="AutoZone"),
        ]
        now = datetime(2026, 12, 9, 20, 0, tzinfo=timezone.utc)
        asks = detect_reserve_adjust_asks(cfg, txns, as_of=date(2026, 12, 9), now=now)
        self.assertEqual(len(asks), 1)
        self.assertEqual(asks[0]["new_cents"], 12500)

        entry = enqueue_photon_ask(
            kind="reserve_adjust",
            key=asks[0]["key"],
            item_id="car-maintenance",
            name="Car maintenance",
            summary="car adjust",
            meta=asks[0],
            now=now,
        )
        res = resolve_photon_ask("y", code=entry["code"], now=now)
        self.assertTrue(res["ok"])

        # Reload updated config ($125/mo): must NOT immediately ask to step to $144/mo!
        updated_cfg = json.loads((self.state / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(updated_cfg["reserves"][0]["monthly_cents"], 12500)
        self.assertEqual(
            detect_reserve_adjust_asks(updated_cfg, txns, as_of=date(2026, 12, 9), now=now),
            [],
        )

    def test_soft_match_photon_yes_and_no_with_preseed_and_not_before(self):
        from budget_bot.reserve_asks import detect_reserve_match_asks
        from budget_bot.rules import evaluate_budget, reserve_matches_txn

        gear = {
            "id": "gear",
            "name": "Gear",
            "monthly_cents": 7500,
            "initial_cents": 30000,
            "start_month": "2026-12",
            "not_before": "2026-12-29",
            "carryover": True,
            "auto_ask": "off",
            "match": r"(?i)gaucho[\s\-]*ninja|lenovo|thinkpad|swappa",
            "soft_match": r"(?i)\bebay\b",
            "soft_match_min_cents": 10000,
            "confirmed_txn_ids": [],
        }
        cfg = {"bills": [], "goals": [], "hardcap_cents": 125000, "reserves": [gear]}
        self._write_cfg(cfg)

        old_ebay = Transaction(id="eb-old", date="2026-12-11", amount_cents=25126, name="eBay", merchant_name="eBay")
        small_ebay = Transaction(id="eb-sm", date="2026-12-30", amount_cents=2000, name="eBay", merchant_name="eBay")
        laptop_ebay = Transaction(id="eb-lap", date="2026-12-30", amount_cents=70000, name="eBay", merchant_name="eBay")
        boots_hard = Transaction(id="gn-1", date="2026-12-30", amount_cents=24600, name="Gaucho Ninja", merchant_name="Gaucho Ninja")

        # Hard match works without Photon ask; old/small eBay ignored; large eBay triggers 1 ask
        self.assertTrue(reserve_matches_txn(gear, boots_hard))
        self.assertFalse(reserve_matches_txn(gear, old_ebay))
        self.assertFalse(reserve_matches_txn(gear, small_ebay))
        self.assertFalse(reserve_matches_txn(gear, laptop_ebay))

        asks = detect_reserve_match_asks(cfg, [old_ebay, small_ebay, laptop_ebay, boots_hard], as_of=date(2026, 12, 30))
        self.assertEqual(len(asks), 1)
        self.assertEqual(asks[0]["txn_id"], "eb-lap")
        # auto_ask: "off" skips adjustment asks
        self.assertEqual(detect_reserve_adjust_asks(cfg, [laptop_ebay], as_of=date(2026, 12, 30)), [])

        # Before confirmation: $700 laptop hits full $700 spend (no gear offset)
        snap_before = evaluate_budget([laptop_ebay], cfg, as_of=date(2026, 12, 30), period_kind="calendar")
        self.assertEqual(snap_before.reserves_offset_cents, 0)
        self.assertEqual(snap_before.spend_to_date, 70000)

        # Photon y confirms laptop -> offsets $300 in Dec ($700 -> $400)
        now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
        entry = enqueue_photon_ask(
            kind="reserve_match_ask",
            key=asks[0]["key"],
            item_id="gear",
            name="Gear",
            summary="eBay $700.00 — count toward Gear?",
            meta=asks[0],
            now=now,
        )
        res = resolve_photon_ask("y", code=entry["code"], now=now)
        self.assertTrue(res["ok"])
        updated_cfg = json.loads((self.state / "config.json").read_text(encoding="utf-8"))
        self.assertIn("eb-lap", updated_cfg["reserves"][0]["confirmed_txn_ids"])
        self.assertEqual(detect_reserve_match_asks(updated_cfg, [laptop_ebay], as_of=date(2026, 12, 30)), [])

        snap_after = evaluate_budget([laptop_ebay], updated_cfg, as_of=date(2026, 12, 30), period_kind="calendar")
        self.assertEqual(snap_after.reserves_offset_cents, 30000)
        self.assertEqual(snap_after.spend_to_date, 40000)

        # If bought in Jan 2027 instead, offset is $375 ($300 initial + $75 Dec)
        laptop_jan = Transaction(id="eb-jan", date="2027-01-02", amount_cents=70000, name="eBay", merchant_name="eBay")
        updated_cfg["reserves"][0]["confirmed_txn_ids"] = ["eb-jan"]
        snap_jan = evaluate_budget([laptop_jan], updated_cfg, as_of=date(2027, 1, 2), period_kind="calendar")
        self.assertEqual(snap_jan.reserves_offset_cents, 37500)
        self.assertEqual(snap_jan.spend_to_date, 32500)

        # Photon n rejects a different large eBay order -> does not draw reserve, no re-ask
        other_ebay = Transaction(id="eb-no", date="2026-12-30", amount_cents=15000, name="eBay", merchant_name="eBay")
        asks2 = detect_reserve_match_asks(updated_cfg, [other_ebay], as_of=date(2026, 12, 30))
        self.assertEqual(len(asks2), 1)
        entry2 = enqueue_photon_ask(
            kind="reserve_match_ask",
            key=asks2[0]["key"],
            item_id="gear",
            name="Gear",
            summary="eBay $150.00 — count toward Gear?",
            meta=asks2[0],
            now=now,
        )
        res2 = resolve_photon_ask("n", code=entry2["code"], now=now)
        self.assertTrue(res2["ok"])
        self.assertEqual(detect_reserve_match_asks(updated_cfg, [other_ebay], as_of=date(2026, 12, 30)), [])


if __name__ == "__main__":
    unittest.main()

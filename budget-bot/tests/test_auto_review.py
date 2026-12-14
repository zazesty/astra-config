#!/usr/bin/env python3
"""Unit tests for auto-review rules, MCC, merchant parse."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from budget_bot.auto_review import apply_review, rule_review
from budget_bot.import_xlsx import correct_known_merchant, extract_mcc, guess_merchant
from budget_bot.models import Transaction
from budget_bot.rules import counts_as_spend


class TestMerchantParse(unittest.TestCase):
    def test_ref_with_mcc(self):
        name = (
            "Withdrawal Debit Card MasterMoney Card REF#: 5365DJLCQTTI 5542 "
            "- CHEVRON 0094800 1700 CASTRO ST OAKLAND CA"
        )
        self.assertEqual(extract_mcc(name), "5542")
        self.assertIn("CHEVRON", guess_merchant(name).upper())

    def test_pos_merchant(self):
        name = "Withdrawal POS #025753 - RALEY’S 321 3360 SAN PABLO DAM RD. SAN"
        self.assertIsNone(extract_mcc(name))
        self.assertIn("RALEY", guess_merchant(name).upper())


class TestRules(unittest.TestCase):
    def test_seed_supplements(self):
        t = Transaction(
            id="1",
            date="2026-03-02",
            amount_cents=536,
            name="SEED.COM 615 HAMPTON",
            merchant_name="SEED.COM",
        )
        r = rule_review(t)
        self.assertEqual(r.category, "Medical & Health")
        self.assertEqual(r.review_status, "auto_accepted")

    def test_divine_dove_charity(self):
        t = Transaction(
            id="1",
            date="2026-01-06",
            amount_cents=200,
            name="SQ *DIVINE DOVE LLC.",
            merchant_name="DIVINE DOVE",
        )
        r = rule_review(t)
        self.assertEqual(r.category, "Charity / Donations")

    def test_vending_dining(self):
        t = Transaction(
            id="1",
            date="2026-02-04",
            amount_cents=400,
            name="CTLP*J AND J VENDING I",
            merchant_name="CTLP*J AND J VENDING",
        )
        r = rule_review(t)
        self.assertEqual(r.category, "Dining Out")

    def test_forklift_academy_cert(self):
        t = Transaction(
            id="fork",
            date="2026-10-22",
            amount_cents=35000,
            name=(
                "Withdrawal 10/22 Forklift Academy Haywar Ca "
                "24765016295940552562235 8299 %% Card 17 #6573"
            ),
            merchant_name="Forklift Academy",
        )
        r = rule_review(t)
        self.assertEqual(r.category, "Irregular Expenses")
        self.assertEqual(r.review_status, "auto_accepted")

    def test_debtoredu_irregular(self):
        t = Transaction(
            id="1",
            date="2026-05-31",
            amount_cents=3990,
            name="001 DEBTOREDU LLC",
            merchant_name="DEBTOREDU",
        )
        r = rule_review(t)
        self.assertEqual(r.category, "Irregular Expenses")

    def test_monument_gas_vs_cstore(self):
        gas = Transaction(
            id="g",
            date="2026-02-09",
            amount_cents=4151,
            name="MONUMENT 76 2300 MONUMENT BLVD",
            merchant_name="MONUMENT 76",
        )
        small = Transaction(
            id="s",
            date="2026-04-18",
            amount_cents=325,
            name="MONUMENT 76 2300 MONUMENT BLVD",
            merchant_name="MONUMENT 76",
        )
        self.assertEqual(rule_review(gas).category, "Gas")
        self.assertEqual(rule_review(small).category, "Misc / Other")

    def test_golden_gate_petro_is_gas(self):
        t = Transaction(
            id="gg",
            date="2026-10-17",
            amount_cents=1253,
            name=(
                "Withdrawal Point Of Sale #629093477369 Golden Gate Pet "
                "El Sobrante Us %% Card 17 #6573"
            ),
            merchant_name="Golden Gate Petro",
        )
        self.assertEqual(rule_review(t).category, "Gas")

    def test_venmo_under_20(self):
        t = Transaction(
            id="v",
            date="2026-01-07",
            amount_cents=1000,
            name="VENMO NAME: ZAVDI ZULIANI",
            merchant_name="VENMO NAME",
        )
        r = rule_review(t)
        self.assertEqual(r.category, "Misc / Other")
        self.assertEqual(r.review_status, "auto_accepted")

    def test_venmo_inflow_is_income(self):
        t = Transaction(
            id="vin",
            date="2026-10-05",
            amount_cents=-7500,
            name="Venmo",
            merchant_name="Venmo",
        )
        r = rule_review(t)
        self.assertEqual(r.category, "Income")
        self.assertEqual(r.review_status, "auto_accepted")
        self.assertEqual(r.reason, "venmo_in_melinda")

    def test_csaa_merchant_not_usaa(self):
        self.assertEqual(
            correct_known_merchant("Withdrawal CSAA INSURANCE", "USAA Insurance"),
            "CSAA Insurance",
        )
        t = Transaction(
            id="csaa",
            date="2026-10-05",
            amount_cents=7009,
            name="Withdrawal Ach Csaa Insurance Type: Billpay Co: Csaa Insurance",
            merchant_name="USAA Insurance",
        )
        r = rule_review(t)
        self.assertEqual(t.merchant_name, "CSAA Insurance")
        self.assertEqual(r.category, "Insurance")

    def test_october_label_fixes(self):
        smog = Transaction(
            id="smog",
            date="2026-10-08",
            amount_cents=13820,
            name="Withdrawal 10/08 Bayside Smog Concord Ca # 7538",
            merchant_name="Bayside Smog",
        )
        self.assertEqual(rule_review(smog).category, "Transportation")
        savers = Transaction(
            id="savers",
            date="2026-10-25",
            amount_cents=323,
            name="Withdrawal Point Of Sale Savers - 1197 Vacaville Ca",
            merchant_name="Savers",
        )
        self.assertEqual(rule_review(savers).category, "Shopping")
        yimby = Transaction(
            id="yimby",
            date="2026-10-23",
            amount_cents=3240,
            name="Withdrawal 10/23 Yes In My Back Yard Www.Yesinmyba Ca # 7299",
            merchant_name="Yes In My Back Yard",
        )
        self.assertEqual(rule_review(yimby).category, "Charity / Donations")
        fee = Transaction(
            id="fx",
            date="2026-10-08",
            amount_cents=14,
            name="Withdrawal Card Fee 10/08 Visa International Transaction Fee",
            merchant_name="Withdrawal Card Fee 10/08 Visa International Transaction Fee",
        )
        fee_r = rule_review(fee)
        self.assertEqual(fee_r.category, "Software & Tools")
        self.assertEqual(fee_r.reason, "owner:hetzner_fx_fee")

    def test_xai_pending_echo_is_excluded(self):
        t = Transaction(
            id="echo",
            date="2026-10-13",
            amount_cents=-1801,
            name="Grok Xai Pending Credit/Return For $18.01 On Card 6573",
            merchant_name="Xai",
        )
        r = rule_review(t)
        self.assertEqual(r.review_status, "excluded")
        self.assertEqual(r.reason, "owner:xai_pending_echo")

    def test_mcc_gas(self):
        t = Transaction(
            id="m",
            date="2026-01-01",
            amount_cents=2000,
            name=(
                "MasterMoney Card REF#: ABC123 5542 - SOME STATION 100 MAIN ST"
            ),
            merchant_name="MasterMoney Card REF#: ABC123 5542",
        )
        r = rule_review(t)
        self.assertEqual(r.category, "Gas")
        self.assertTrue(r.reason.startswith("mcc:") or r.category == "Gas")
        # merchant should be refreshed off the opaque REF# label
        self.assertNotIn("REF#", (t.merchant_name or "").upper())

    def test_credit_voucher_is_refund_not_income(self):
        t = Transaction(
            id="r",
            date="2026-08-16",
            amount_cents=-750,
            name="Withdrawal Adjustment Debit Card Credit Voucher",
        )
        r = rule_review(t)
        self.assertNotEqual(r.category, "Income")
        self.assertEqual(r.review_status, "auto_accepted")
        self.assertEqual(r.reason, "inflow_refund")

    def test_st_vin_charity_not_contra_costa_income(self):
        t = Transaction(
            id="sv",
            date="2026-08-02",
            amount_cents=1013,
            name=(
                "Withdrawal Debit Card MasterMoney Card - "
                "THE SOCIETY OF ST. VIN 2815 CONTRA COSTA"
            ),
            merchant_name="THE SOCIETY OF ST. VIN 2815 CONTRA COSTA",
            institution="1st-norcal",
        )
        r = rule_review(t)
        self.assertEqual(r.category, "Shopping")
        self.assertEqual(r.review_status, "auto_accepted")

    def test_co_contra_deposit_is_income(self):
        t = Transaction(
            id="cc",
            date="2026-03-11",
            amount_cents=-82400,
            name="Deposit CONTRA - CO: CONTRA",
            merchant_name="CONTRA",
        )
        r = rule_review(t)
        self.assertEqual(r.category, "Income")

    def test_import_dedupe_exclude_survives_review(self):
        t = Transaction(
            id="imp",
            date="2026-08-03",
            amount_cents=2700,
            name="Recurring Withdrawal Debit Card MasterMoney Card - US MOBILE",
            merchant_name="US MOBILE",
            institution="1st-norcal",
            excluded=True,
        )
        apply_review([t])
        self.assertTrue(t.excluded)

    def test_plaid_statement_twin_stays_excluded(self):
        t = Transaction(
            id="plaid-twin",
            date="2026-08-03",
            amount_cents=2700,
            name="Recurring Withdrawal Debit Card MasterMoney Card",
            merchant_name="MasterMoney Card",
            institution="1st-northern-california-credit-union",
            excluded=True,
            transfer=False,
        )
        apply_review([t])
        self.assertTrue(t.excluded)

    def test_review_revives_unique_plaid_debit_then_dedupe_reexcludes_twin(self):
        """Plaid TRANSFER_OUT repair must not leave statement twins counting.

        Unique post-statement MasterMoney should stay live; same date+amount
        as a PDF/xlsx row must be excluded again after persist.
        """
        from budget_bot.dedupe import apply_import_plaid_dedupe

        unique = Transaction(
            id="plaid-unique",
            date="2026-09-03",
            amount_cents=9200,
            name="Withdrawal Debit Card MasterMoney Card",
            merchant_name="MasterMoney Card",
            institution="1st-northern-california-credit-union",
            excluded=True,
            transfer=True,
        )
        stmt = Transaction(
            id="norcal-20260826-twin",
            date="2026-08-26",
            amount_cents=14584,
            name="Withdrawal Debit Card MasterMoney Card - AIRGAS",
            institution="1st-norcal",
        )
        twin = Transaction(
            id="plaid-twin-xfer",
            date="2026-08-26",
            amount_cents=14584,
            name="Withdrawal Debit Card MasterMoney Card",
            merchant_name="MasterMoney Card",
            institution="1st-northern-california-credit-union",
            excluded=True,
            transfer=True,
        )
        apply_review([unique, stmt, twin])
        self.assertFalse(unique.transfer)
        self.assertFalse(unique.excluded)
        self.assertFalse(twin.transfer)
        self.assertFalse(twin.excluded)
        apply_import_plaid_dedupe([unique, stmt, twin])
        self.assertFalse(unique.excluded)
        self.assertTrue(twin.excluded)
        self.assertFalse(stmt.excluded)

    def test_apple_bill_is_saas(self):
        t = Transaction(
            id="a",
            date="2026-08-07",
            amount_cents=99,
            name="Recurring Withdrawal Debit Card MasterMoney Card - APPLE.COM/BILL",
            merchant_name="APPLE.COM/BILL ONE APPLE PARK CUPERTINO CA",
        )
        r = rule_review(t)
        self.assertEqual(r.category, "Software & Tools")
        self.assertEqual(r.review_status, "auto_accepted")

    def test_valve_entertainment(self):
        t = Transaction(
            id="v",
            date="2026-08-20",
            amount_cents=500,
            name="Valve Corporation",
            merchant_name="Valve Corporation",
            institution="paypal",
        )
        r = rule_review(t)
        self.assertEqual(r.category, "Entertainment & Subs")
        self.assertEqual(r.review_status, "auto_accepted")

    def test_miharu_dining(self):
        t = Transaction(
            id="m",
            date="2026-08-30",
            amount_cents=1350,
            name="TST*MIHARU ICE CREAM L 1951 TELEGRAPH AVE",
            merchant_name="TST*MIHARU ICE CREAM L 1951 TELEGRAPH AVE",
        )
        r = rule_review(t)
        self.assertEqual(r.category, "Dining Out")

    def test_alliant_funding_excluded(self):
        t = Transaction(
            id="a",
            date="2026-09-10",
            amount_cents=5000,
            name="Withdrawal ALLIANT CU",
            merchant_name="Withdrawal ALLIANT CU",
            institution="1st-northern-california-credit-union",
        )
        txns, _ = apply_review([t])
        self.assertTrue(txns[0].excluded)
        self.assertTrue(txns[0].transfer)
        self.assertEqual(txns[0].category, "Transfer")

    def test_alliant_inbound_newaccdep_excluded(self):
        t = Transaction(
            id="ain",
            date="2026-09-10",
            amount_cents=-5000,
            name="Deposit Ach Alliant Cu Type: Newaccdep Id: 0271081528 Co: Alliant Cu",
            merchant_name="Alliant Cu",
            institution="alliant-credit-union",
        )
        txns, _ = apply_review([t])
        self.assertTrue(txns[0].excluded)
        self.assertTrue(txns[0].transfer)
        self.assertEqual(txns[0].category, "Transfer")

    def test_paypal_acctverify_excluded(self):
        t = Transaction(
            id="pv",
            date="2026-09-11",
            amount_cents=7,
            name="Withdrawal Ach Paypal Type: Acctverify Id: Paypalrd33 Data: Verifybank Co: Paypal",
            merchant_name="Paypal",
            institution="alliant-credit-union",
        )
        txns, _ = apply_review([t])
        self.assertTrue(txns[0].excluded)
        self.assertTrue(txns[0].transfer)
        self.assertEqual(txns[0].category, "Transfer")

    def test_ebay_acctverify_is_transfer_not_sale(self):
        t = Transaction(
            id="ev",
            date="2026-09-18",
            amount_cents=-9,
            name="Deposit Ach Ebay Comizoedzdv Type: Acctverify Id: 795397186 Data: Acctverify Co:",
            merchant_name="eBay",
            institution="alliant-credit-union",
        )
        txns, _ = apply_review([t])
        self.assertTrue(txns[0].excluded)
        self.assertTrue(txns[0].transfer)
        self.assertEqual(txns[0].category, "Transfer")

    def test_alliant_membership_share_excluded(self):
        t = Transaction(
            id="share",
            date="2026-09-08",
            amount_cents=-500,
            name="Deposit",
            merchant_name="Deposit",
            institution="alliant-credit-union",
        )
        txns, _ = apply_review([t])
        self.assertTrue(txns[0].excluded)
        self.assertTrue(txns[0].transfer)
        self.assertEqual(txns[0].category, "Transfer")

    def test_ebay_deposit_is_sale_not_refund(self):
        t = Transaction(
            id="e",
            date="2026-08-12",
            amount_cents=-19458,
            name="Deposit eBay Com3D4HFRMI - CO: eBay Com3D4HFRMI",
            merchant_name="eBay",
        )
        r = rule_review(t)
        self.assertEqual(r.category, "Income")
        txns, _ = apply_review([t])
        self.assertEqual(txns[0].category, "Income")
        self.assertFalse(counts_as_spend(txns[0]))

    def test_credit_voucher_still_nets(self):
        t = Transaction(
            id="v",
            date="2026-08-16",
            amount_cents=-750,
            name="Withdrawal Adjustment Debit Card Credit Voucher 08/13/2026 REF#: 6225DJTMX7YJ 4814 - US MOBILE",
            merchant_name="US MOBILE",
        )
        r = rule_review(t)
        self.assertEqual(r.reason, "inflow_refund")
        txns, _ = apply_review([t])
        self.assertTrue(counts_as_spend(txns[0]))

    def test_zima_uv_case(self):
        t = Transaction(
            id="z",
            date="2026-09-06",
            amount_cents=8739,
            name="Withdrawal Debit Card MasterMoney Card",
            merchant_name="Withdrawal Debit Card MasterMoney Card",
        )
        r = rule_review(t)
        self.assertEqual(r.category, "Medical & Health")

    def test_walgreens_snack_not_pharmacy(self):
        t = Transaction(
            id="w",
            date="2026-09-06",
            amount_cents=548,
            name="Withdrawal POS #240263 - WALGREENS",
            merchant_name="WALGREENS",
        )
        r = rule_review(t)
        self.assertEqual(r.category, "Dining Out")
        self.assertEqual(r.review_status, "auto_accepted")

    def test_mostly_honda_transportation(self):
        t = Transaction(
            id="h",
            date="2026-09-10",
            amount_cents=12403,
            name="Withdrawal POS #503703 - MOSTLY HONDA",
            merchant_name="MOSTLY HONDA",
            category="Food and Drink",
        )
        r = rule_review(t)
        self.assertEqual(r.category, "Transportation")
        self.assertEqual(r.review_status, "auto_accepted")


class TestSeptember2026Labels(unittest.TestCase):
    def test_cnc_textbook_and_theatre_donation(self):
        book = Transaction(
            id="book",
            date="2026-09-01",
            amount_cents=7500,
            name="Withdrawal Debit Card MasterMoney Card - WWW.CAMINSTRUCTOR.COM",
            merchant_name="WWW.CAMINSTRUCTOR.COM",
        )
        gift = Transaction(
            id="gift",
            date="2026-09-09",
            amount_cents=2573,
            name="Withdrawal Debit Card MasterMoney Card - EB *CONTRA COSTA COLLE",
            merchant_name="EB *CONTRA COSTA COLLE",
        )
        self.assertEqual(rule_review(book).category, "Shopping")
        self.assertEqual(rule_review(gift).category, "Charity / Donations")

    def test_le_donation_once_then_ask(self):
        once = Transaction(
            id="le",
            date="2026-09-21",
            amount_cents=2091,
            name="Law Enforcement",
            merchant_name="Law Enforcement",
        )
        again = Transaction(
            id="le2",
            date="2026-11-02",
            amount_cents=2000,
            name="Law Enforcement Against Drugs",
            merchant_name="Law Enforcement",
        )
        first = rule_review(once)
        second = rule_review(again)
        self.assertEqual(first.category, "Charity / Donations")
        self.assertEqual(first.review_status, "auto_accepted")
        self.assertEqual(second.review_status, "needs_review")

    def test_dec_2026_paypal_insurance_refund_nets_spend(self):
        t = Transaction(
            id="pp91",
            date="2026-12-13",
            amount_cents=-9100,
            name="Payment from CSAA",
            merchant_name="CSAA",
            institution="paypal",
            category="TRANSFER_IN",
            transfer=True,
            excluded=True,
        )
        r = rule_review(t)
        self.assertEqual(r.category, "Insurance")
        self.assertEqual(r.reason, "owner:paypal_insurance_refund_91")
        txns, _ = apply_review([t])
        self.assertFalse(txns[0].transfer)
        self.assertFalse(txns[0].excluded)
        self.assertTrue(counts_as_spend(txns[0]))


if __name__ == "__main__":
    unittest.main()

# Copyright (c) 2026, Dokos SAS and contributors
# For license information, please see license.txt

"""Unit tests for the JRFI parser, run against the REAL Lyra sample journal.

Fixture: ``test_data/jrfi_sample.csv`` — Lyra's own demo JRFI (synthetic data).
"""

import os
from decimal import Decimal

from frappe.tests.utils import FrappeTestCase

from payments.payment_gateways.doctype.lyra_settings.jrfi_parser import (
	assert_settlement_reconciles,
	parse_jrfi,
)

_FIXTURE = os.path.join(os.path.dirname(__file__), "test_data", "jrfi_sample.csv")


def _load_sample() -> str:
	with open(_FIXTURE, encoding="utf-8") as handle:
		return handle.read()


def _item_by_order(payout: dict, order_id: str) -> dict:
	return next(i for i in payout["items"] if i["gateway_reference"] == order_id)


class TestJrfiParser(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.payout = parse_jrfi(_load_sample())

	# ---- wire / payout header --------------------------------------------
	def test_wire_reference_is_the_idempotency_key(self):
		self.assertEqual(self.payout["gateway_payout_id"], "LYRA COLLECT 20011698300067")

	def test_wire_header_fields(self):
		self.assertEqual(self.payout["currency"], "EUR")
		self.assertEqual(self.payout["payout_date"], "2020-01-16")
		self.assertEqual(self.payout["wire_iban"], "FR76XXXXXXXXXXXXXXXXXXX0218")
		# WIRE_AMOUNT 1689 minor -> 16.89 major
		self.assertAlmostEqual(self.payout["wire_amount"], 16.89, places=2)

	def test_item_count_matches_fin_lines_number(self):
		self.assertEqual(len(self.payout["items"]), 5)
		self.assertEqual(self.payout["fin"]["lines_number"], 5)

	# ---- a matched DEBIT line --------------------------------------------
	def test_matched_debit_gross_fee_net_and_ids(self):
		item = _item_by_order(self.payout, "000001258")
		self.assertEqual(item["type_operation"], "DEBIT")
		# BRUT 2540 -> 25.40, NET 2514 -> 25.14, fee = BRUT-NET = 26 -> 0.26
		self.assertAlmostEqual(item["gross_amount"], 25.40, places=2)
		self.assertAlmostEqual(item["net_amount"], 25.14, places=2)
		self.assertAlmostEqual(item["fee_amount"], 0.26, places=2)
		# ORDER_ID = REST orderId = PSL gateway_reference (what _match_psl keys on)
		self.assertEqual(item["gateway_reference"], "000001258")
		# TRANSACTION_UUID = REST uuid = PSL gateway_charge_id (kept for a future matcher)
		self.assertEqual(item["gateway_charge_id"], "5b23e2de28d54261b4b2f99504cc06ad")

	def test_fractional_cent_charges_use_decimal(self):
		charges = _item_by_order(self.payout, "000001258")["charges"]
		# SCHEME 0.235 cents -> 0.00235 EUR, BANK 14.765 cents -> 0.14765 EUR, exact Decimals
		self.assertEqual(charges["scheme"], Decimal("0.00235"))
		self.assertEqual(charges["bank"], Decimal("0.14765"))
		self.assertEqual(charges["interchange"], Decimal("0.07"))
		self.assertEqual(charges["commission"], Decimal("0.22"))
		# Invariant in the sample: interchange + scheme + bank == commission (HT)
		self.assertEqual(charges["interchange"] + charges["scheme"] + charges["bank"], charges["commission"])

	# ---- an unmatched OTHER_OPERATIONS line ------------------------------
	def test_other_operations_line_is_unmatched(self):
		others = [i for i in self.payout["items"] if i["type_operation"] == "OTHER"]
		self.assertEqual(len(others), 1)
		item = others[0]
		self.assertEqual(item["type_operation_raw"], "OTHER_OPERATIONS")
		# No ORDER_ID and no UUID -> stays unmatched (create_payout_from_data leaves PSL/mode empty)
		self.assertIsNone(item["gateway_reference"])
		self.assertIsNone(item["gateway_charge_id"])
		# BRUT 12 == NET 12 -> gross 0.12, fee 0.0
		self.assertAlmostEqual(item["gross_amount"], 0.12, places=2)
		self.assertAlmostEqual(item["net_amount"], 0.12, places=2)
		self.assertAlmostEqual(item["fee_amount"], 0.0, places=2)

	# ---- a REFUND line ---------------------------------------------------
	def test_refund_line_is_negative_and_links_original_txn(self):
		refunds = [i for i in self.payout["items"] if i["type_operation"] == "REFUND"]
		self.assertEqual(len(refunds), 1)
		item = refunds[0]
		# BRUT -1150 -> -11.50, NET -1162 -> -11.62, fee = BRUT-NET = 12 -> 0.12
		self.assertAlmostEqual(item["gross_amount"], -11.50, places=2)
		self.assertAlmostEqual(item["net_amount"], -11.62, places=2)
		self.assertAlmostEqual(item["fee_amount"], 0.12, places=2)
		self.assertEqual(item["gateway_reference"], "000001252")
		self.assertEqual(item["original_transaction_uuid"], "8aa191426f336ef8016fa9e130830856")

	# ---- reconciliation guard (JRFI is the source of truth) --------------
	def test_malformed_sample_fails_reconciliation(self):
		# The demo file's FIN HT/VAT are transposed (FEES_HT 0.18 / FEES_VAT 0.92 vs. real 0.92 / 0.18)
		# and its wire total is nonsense: booking must fail loudly, not post a wrong split.
		with self.assertRaises(ValueError) as ctx:
			assert_settlement_reconciles(self.payout)
		message = str(ctx.exception)
		self.assertIn("does not reconcile", message)
		self.assertIn("Fee ex-VAT (HT)", message)
		self.assertIn("Fee VAT", message)
		self.assertIn("Wire total", message)

	def test_reconciling_file_passes_and_exposes_settlement_fees(self):
		text = (
			"RECORD_CODE;CURRENCY;WIRE_REFERENCE;WIRE_AMOUNT;WIRE_EXECUTION_DATE\n"
			"TITRE;EUR;WIRE-OK;4900;2020-01-16\n"
			"RECORD_CODE;TYPE_OPERATION;ORDER_ID;BRUT_AMOUNT;NET_AMOUNT;COMMISSION_AMOUNT\n"
			"DETAIL;DEBIT;ORD-1;5000;4900;83\n"  # TTC 1.00, HT 0.83, VAT 0.17
			"RECORD_CODE;LINES_NUMBER;FEES_TTC_AMOUNT;FEES_HT_AMOUNT;FEES_VAT_AMOUNT\n"
			"FIN;1;100;83;17\n"
		)
		data = parse_jrfi(text)
		assert_settlement_reconciles(data)  # must not raise
		self.assertAlmostEqual(data["settlement_fees"]["ttc"], 1.00, places=2)
		self.assertAlmostEqual(data["settlement_fees"]["ht"], 0.83, places=2)
		self.assertAlmostEqual(data["settlement_fees"]["vat"], 0.17, places=2)

	def test_transposed_fin_fees_fail_reconciliation(self):
		# Same file with FEES_HT and FEES_VAT swapped -> reconciliation must catch it and throw.
		text = (
			"RECORD_CODE;CURRENCY;WIRE_REFERENCE;WIRE_AMOUNT;WIRE_EXECUTION_DATE\n"
			"TITRE;EUR;WIRE-BAD;4900;2020-01-16\n"
			"RECORD_CODE;TYPE_OPERATION;ORDER_ID;BRUT_AMOUNT;NET_AMOUNT;COMMISSION_AMOUNT\n"
			"DETAIL;DEBIT;ORD-1;5000;4900;83\n"
			"RECORD_CODE;LINES_NUMBER;FEES_TTC_AMOUNT;FEES_HT_AMOUNT;FEES_VAT_AMOUNT\n"
			"FIN;1;100;17;83\n"  # HT/VAT transposed
		)
		with self.assertRaises(ValueError):
			assert_settlement_reconciles(parse_jrfi(text))

	def test_missing_fin_block_fails_reconciliation(self):
		text = (
			"RECORD_CODE;CURRENCY;WIRE_REFERENCE;WIRE_AMOUNT;WIRE_EXECUTION_DATE\n"
			"TITRE;EUR;WIRE-NOFIN;4900;2020-01-16\n"
			"RECORD_CODE;TYPE_OPERATION;ORDER_ID;BRUT_AMOUNT;NET_AMOUNT;COMMISSION_AMOUNT\n"
			"DETAIL;DEBIT;ORD-1;5000;4900;83\n"
		)
		with self.assertRaises(ValueError):
			assert_settlement_reconciles(parse_jrfi(text))

	# ---- robustness ------------------------------------------------------
	def test_columns_are_resolved_by_name_not_position(self):
		# A DETAIL header with a DIFFERENT column order must still map every value correctly.
		text = (
			"RECORD_CODE;RECORD_DATE;Version;ENTITY_CODE;ACTIVITY;CURRENCY;WIRE_IBAN;"
			"WIRE_REFERENCE;WIRE_AMOUNT;WIRE_EXECUTION_DATE\n"
			"TITRE;2020-01-16T20:00Z;TABLE_JRFI_V1;CL1;SHOP;EUR;FR76X;WIRE-1;5000;2020-01-16\n"
			# NET before BRUT, UUID before ORDER_ID -> positions swapped vs. the real file
			"RECORD_CODE;TYPE_OPERATION;NET_AMOUNT;BRUT_AMOUNT;TRANSACTION_UUID;ORDER_ID\n"
			"DETAIL;DEBIT;4900;5000;uuid-xyz;ORD-9\n"
		)
		item = parse_jrfi(text)["items"][0]
		self.assertEqual(item["gateway_reference"], "ORD-9")
		self.assertEqual(item["gateway_charge_id"], "uuid-xyz")
		self.assertAlmostEqual(item["gross_amount"], 50.00, places=2)
		self.assertAlmostEqual(item["net_amount"], 49.00, places=2)
		self.assertAlmostEqual(item["fee_amount"], 1.00, places=2)

	def test_fee_falls_back_to_commission_when_net_empty(self):
		text = (
			"RECORD_CODE;CURRENCY;WIRE_REFERENCE;WIRE_AMOUNT;WIRE_EXECUTION_DATE\n"
			"TITRE;EUR;WIRE-2;4970;2020-01-16\n"
			"RECORD_CODE;TYPE_OPERATION;ORDER_ID;BRUT_AMOUNT;NET_AMOUNT;COMMISSION_AMOUNT\n"
			"DETAIL;DEBIT;ORD-1;5000;;30\n"  # NET empty -> fee = COMMISSION 30, net = 5000-30
		)
		item = parse_jrfi(text)["items"][0]
		self.assertAlmostEqual(item["fee_amount"], 0.30, places=2)
		self.assertAlmostEqual(item["net_amount"], 49.70, places=2)

	def test_missing_titre_block_raises(self):
		text = "RECORD_CODE;TYPE_OPERATION;ORDER_ID;BRUT_AMOUNT;NET_AMOUNT\nDETAIL;DEBIT;ORD-1;5000;4900\n"
		with self.assertRaises(ValueError):
			parse_jrfi(text)

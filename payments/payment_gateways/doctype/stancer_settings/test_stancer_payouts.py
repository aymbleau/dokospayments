# Copyright (c) 2026, Dokos SAS and contributors
# For license information, please see license.txt

"""Stancer payouts, with the shapes of payouts that could not be explained from the books: rejected
direct debits netted in a payout, a payout that takes money back, a payment made twice and a payout
that does not add up."""

import time
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import flt

from payments.payment_gateways.doctype.stancer_settings.stancer_controller import StancerController
from payments.payment_gateways.doctype.stancer_settings.stancer_settings import pick_processed_payment

GATEWAY = "_Test Stancer Payouts"
COMPANY = "_Test Company"
CONTROLLER = "payments.payment_gateways.doctype.stancer_settings.stancer_controller"


def payment(id, amount, status="captured", order_id=None, **kwargs):
	return {"id": id, "amount": amount, "currency": "eur", "status": status, "order_id": order_id, **kwargs}


def dispute(id, payment_id, amount, payout=None, response="MD06"):
	return {
		"id": id,
		"payment": payment_id,
		"amount": amount,
		"currency": "eur",
		"fee": 500,
		"type": "reject",
		"response": response,
		"payout": payout,
		"created": int(time.time()),
	}


def payout(id, reference, amount, fees, fees_vat):
	return {
		"id": id,
		"reference": reference,
		"currency": "eur",
		"amount": amount,
		"fees": fees,
		"fees_vat": fees_vat,
		"status": "paid",
		"date": int(time.time()),
		"date_bank": frappe.utils.nowdate(),
	}


class TestStancerPayouts(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not frappe.db.exists("Payment Gateway", GATEWAY):
			frappe.get_doc(
				{"doctype": "Payment Gateway", "gateway": GATEWAY, "gateway_settings": "Stancer Settings"}
			).insert(ignore_permissions=True)

	def setUp(self):
		frappe.db.delete("Payment Reconciliation Issue", {"payment_gateway": GATEWAY})
		frappe.db.delete("Payout", {"payment_gateway": GATEWAY})
		frappe.db.delete("Payment Session Log", {"payment_gateway": GATEWAY})
		# The gateway has no Payment Gateway Account, and a test site has no default company.
		self.enterContext(patch("payments.payouts._gateway_company", return_value=COMPANY))

	def _controller(self, payouts=(), payments=None, disputes=(), refunds=()):
		"""A controller whose Stancer account holds the given objects."""
		payments = payments or {}
		settings = MagicMock()
		settings.get_payouts_api.return_value.list_all.return_value = list(payouts)
		settings.get_payouts_api.return_value.get_one.side_effect = lambda id: next(
			p for p in payouts if p["id"] == id
		)
		settings.get_disputes_api.return_value.list_all.return_value = list(disputes)
		settings.get_refunds_api.return_value.list_all.return_value = list(refunds)

		def list_payments(key, params=None):
			params = params or {}
			if "payout" in params:
				return list(payments.get(params["payout"], []))
			return [
				p for rows in payments.values() for p in rows if p.get("order_id") == params.get("order_id")
			]

		settings.get_payments_api.return_value.list_all.side_effect = list_payments
		return StancerController(GATEWAY, settings=settings)

	def _session(self, **kwargs):
		psl = frappe.new_doc("Payment Session Log")
		psl.payment_gateway = GATEWAY
		psl.flags.skip_attempt_guards = True
		psl.update(kwargs)
		psl.insert(ignore_permissions=True)
		return psl

	def _issues(self, issue_type):
		return frappe.get_all(
			"Payment Reconciliation Issue",
			filters={"payment_gateway": GATEWAY, "issue_type": issue_type},
			fields=["name", "gateway_reference", "amount", "payout", "status", "payment_session_log"],
		)

	# ---- what a payout is made of ---------------------------------------
	def test_rejected_debits_are_netted_in_the_payout(self):
		"""One card payment of 720.00 and ten direct debits rejected at once: 646.45 reaches the bank."""
		debits = [payment(f"paym_d{i}", 11640, "disputed") for i in range(7)]
		debits += [payment(f"paym_e{i}", 78990, "disputed") for i in range(3)]
		remote = payout("pout_rejects", "1000101", 64645, 6129, 1226)
		controller = self._controller(
			payouts=[remote],
			payments={"pout_rejects": [payment("paym_card", 72000), *debits]},
			disputes=[dispute(f"dspt_{p['id']}", p["id"], p["amount"], "pout_rejects") for p in debits],
		)

		data = controller._fetch_payout("pout_rejects")

		by_type = {}
		for item in data["items"]:
			by_type.setdefault(item["item_type"], []).append(item)
		self.assertEqual(len(by_type["Payment"]), 11)
		self.assertEqual(len(by_type["Dispute"]), 10)
		self.assertNotIn("Adjustment", by_type)
		self.assertFalse(data["discrepancy"])
		self.assertAlmostEqual(sum(flt(i["gross_amount"]) for i in by_type["Dispute"]), -3184.50)
		self.assertAlmostEqual(sum(flt(i["net_amount"]) for i in data["items"]), 646.45)
		self.assertEqual(data["declared_net_amount"], 646.45)
		self.assertEqual(data["gateway_payout_reference"], "1000101")
		# Fees are Stancer's own figures, VAT included: no local rate is applied.
		self.assertEqual(data["raw"]["settlement_fees"], {"ht": 61.29, "vat": 12.26})

	def test_payout_can_take_money_back(self):
		debits = [payment(f"paym_d{i}", 11640, "disputed") for i in range(4)]
		paid = [payment("paym_a", 1000), payment("paym_b", 1000)]
		controller = self._controller(
			payouts=[payout("pout_negative", "1000102", -497, 2081, 416)],
			payments={"pout_negative": paid + debits},
			disputes=[dispute(f"dspt_{p['id']}", p["id"], p["amount"], "pout_negative") for p in debits],
		)

		data = controller._fetch_payout("pout_negative")

		self.assertFalse(data["discrepancy"])
		self.assertAlmostEqual(sum(flt(i["net_amount"]) for i in data["items"]), -4.97)

	def test_payout_that_does_not_add_up_carries_an_adjustment(self):
		controller = self._controller(
			payouts=[payout("pout_gap", "1000103", -1163886, 51, 10)],
			payments={"pout_gap": [payment("paym_a", 700), payment("paym_b", 1680)]},
		)

		data = controller._fetch_payout("pout_gap")

		adjustment = next(i for i in data["items"] if i["item_type"] == "Adjustment")
		self.assertTrue(data["discrepancy"])
		self.assertAlmostEqual(adjustment["gross_amount"], -11662.05)
		# With the adjustment, the items still add up to what hits the bank.
		self.assertAlmostEqual(sum(flt(i["net_amount"]) for i in data["items"]), -11638.86)

	# ---- ingestion -------------------------------------------------------
	def test_sync_records_the_payout_and_raises_each_rejected_debit(self):
		debits = [payment(f"paym_d{i}", 11640, "disputed") for i in range(2)]
		controller = self._controller(
			payouts=[payout("pout_sync", "1587000", -200, 1000, 200)],
			payments={"pout_sync": [payment("paym_ok", 1000), *debits]},
			disputes=[dispute(f"dspt_{p['id']}", p["id"], p["amount"], "pout_sync") for p in debits],
		)
		self._session(gateway_reference="paym_ok", status="Paid")

		with patch("payments.payouts.settlement_accounts_ready", return_value=False):
			controller.sync_payouts()
			controller.sync_payouts()  # the next daily run creates nothing new

		name = frappe.db.get_value("Payout", {"gateway_payout_id": "pout_sync"})
		doc = frappe.get_doc("Payout", name)
		self.assertEqual(frappe.db.count("Payout", {"payment_gateway": GATEWAY}), 1)
		# Without the fees-at-payout accounts the payout is a record only: nothing is booked.
		self.assertEqual(doc.docstatus, 0)
		self.assertFalse(doc.journal_entry)
		self.assertEqual(doc.gateway_payout_reference, "1587000")
		self.assertAlmostEqual(flt(doc.net_amount), flt(doc.declared_net_amount))

		chargebacks = self._issues("Chargeback")
		self.assertEqual(len(chargebacks), 2)
		self.assertEqual({i.payout for i in chargebacks}, {name})
		self.assertEqual({flt(i.amount) for i in chargebacks}, {116.40})
		self.assertFalse(self._issues("Unbooked Payment"))

	def test_resolved_issue_is_not_raised_again(self):
		pending = dispute("dspt_pending", "paym_old", 45360)
		controller = self._controller(disputes=[pending])

		controller.sync_disputes()
		issue = self._issues("Chargeback")[0]
		frappe.db.set_value("Payment Reconciliation Issue", issue.name, "status", "Resolved")

		# The payout that finally deducts the dispute reads the same object again.
		pending["payout"] = "pout_later"
		controller = self._controller(
			payouts=[payout("pout_later", "1600000", -45360 - 600, 500, 100)],
			payments={"pout_later": []},
			disputes=[pending],
		)
		with patch("payments.payouts.settlement_accounts_ready", return_value=False):
			controller.sync_payouts()

		self.assertEqual([i.status for i in self._issues("Chargeback")], ["Resolved"])

	def test_payout_that_does_not_add_up_is_held_and_raised(self):
		controller = self._controller(
			payouts=[payout("pout_gap", "1000103", -1163886, 51, 10)],
			payments={"pout_gap": [payment("paym_a", 700), payment("paym_b", 1680)]},
		)
		self._session(gateway_reference="paym_a", status="Paid")
		self._session(gateway_reference="paym_b", status="Paid")

		# Even with the accounts to book against, a payout that does not add up waits for a human.
		with patch("payments.payouts.settlement_accounts_ready", return_value=True):
			controller.sync_payouts()

		doc = frappe.get_doc("Payout", {"gateway_payout_id": "pout_gap"})
		self.assertEqual(doc.docstatus, 0)
		self.assertEqual(doc.status, "Discrepancy")
		discrepancy = self._issues("Payout Discrepancy")
		self.assertEqual(len(discrepancy), 1)
		self.assertAlmostEqual(flt(discrepancy[0].amount), 11662.05)

	def test_old_payouts_are_left_alone(self):
		old = payout("pout_old", "1000001", 1000, 0, 0)
		old["date_bank"] = "2020-01-01"
		controller = self._controller(payouts=[old], payments={"pout_old": [payment("paym_x", 1000)]})

		controller.sync_payouts()

		self.assertFalse(frappe.db.exists("Payout", {"gateway_payout_id": "pout_old"}))

	# ---- a payment made twice --------------------------------------------
	def test_second_payment_of_an_order_is_raised_as_duplicate(self):
		"""The customer paid by direct debit, then by card three minutes later: only one is booked."""
		booked = self._session(gateway_reference="pi_order", gateway_charge_id="paym_sepa", status="Paid")
		card = payment("paym_card", 11640, order_id=booked.correlation_id)
		controller = self._controller(
			payouts=[payout("pout_dup", "1000104", 11525, 96, 19)], payments={"pout_dup": [card]}
		)

		with patch("payments.payouts.settlement_accounts_ready", return_value=False):
			controller.sync_payouts()

		duplicates = self._issues("Duplicate Payment")
		self.assertEqual([i.gateway_reference for i in duplicates], ["paym_card"])
		self.assertFalse(self._issues("Unbooked Payment"))
		item = frappe.get_doc("Payout", {"gateway_payout_id": "pout_dup"}).items[0]
		self.assertFalse(item.payment_session_log)

	def test_payment_never_booked_is_raised(self):
		controller = self._controller(
			payouts=[payout("pout_lost", "1700000", 5000, 0, 0)],
			payments={"pout_lost": [payment("paym_lost", 5000, order_id="unknown-order")]},
		)

		with patch("payments.payouts.settlement_accounts_ready", return_value=False):
			controller.sync_payouts()

		self.assertEqual([i.gateway_reference for i in self._issues("Unbooked Payment")], ["paym_lost"])

	def test_session_paid_before_the_payment_id_was_kept_is_matched(self):
		session = self._session(gateway_reference="pi_legacy", status="Paid")
		paid = payment("paym_legacy", 5000, order_id=session.correlation_id)
		controller = self._controller(
			payouts=[payout("pout_legacy", "1700001", 5000, 0, 0)], payments={"pout_legacy": [paid]}
		)

		with patch("payments.payouts.settlement_accounts_ready", return_value=False):
			controller.sync_payouts()

		item = frappe.get_doc("Payout", {"gateway_payout_id": "pout_legacy"}).items[0]
		self.assertEqual(item.payment_session_log, session.name)
		self.assertEqual(
			frappe.db.get_value("Payment Session Log", session.name, "gateway_charge_id"), "paym_legacy"
		)
		self.assertFalse(self._issues("Unbooked Payment") + self._issues("Duplicate Payment"))

	def test_poll_books_the_successful_payment_and_raises_the_other(self):
		session = self._session(gateway_reference="pi_twice")
		controller = self._controller()
		attempts = [payment("paym_sepa", 11640, "to_capture"), payment("paym_card", 11640)]
		controller.settings.get_intent_payments.return_value = attempts
		controller.settings.get_processed_payment.return_value = pick_processed_payment(attempts)

		state, payload = controller._fetch_remote_state(session)
		controller._capture_gateway_ids(session, payload)

		self.assertEqual(state.value, "Paid")
		self.assertEqual(session.gateway_charge_id, "paym_sepa")
		self.assertEqual([i.gateway_reference for i in self._issues("Duplicate Payment")], ["paym_card"])

	def test_failed_retry_does_not_hide_the_payment_that_succeeded(self):
		attempts = [payment("paym_sepa", 11640, "captured"), payment("paym_card", 11640, "refused")]
		self.assertEqual(pick_processed_payment(attempts)["id"], "paym_sepa")
		self.assertEqual(pick_processed_payment(attempts[1:])["id"], "paym_card")
		self.assertEqual(pick_processed_payment([]), {})

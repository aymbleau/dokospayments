# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from payments.payment_gateways.doctype.stripe_settings.stripe_controller import StripeController
from payments.types import SessionStates, TxData

GATEWAY = "_Test Stripe V2"


class TestStripeController(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not frappe.db.exists("Payment Gateway", GATEWAY):
			frappe.get_doc(
				{"doctype": "Payment Gateway", "gateway": GATEWAY, "gateway_settings": "Stripe Settings"}
			).insert(ignore_permissions=True)

	def setUp(self):
		frappe.db.delete("Payment Session Log Line")
		frappe.db.delete("Payment Session Log")

	def _psl(self, **kwargs):
		psl = frappe.new_doc("Payment Session Log")
		psl.payment_gateway = GATEWAY
		for k, v in kwargs.items():
			setattr(psl, k, v)
		psl.insert(ignore_permissions=True)
		return psl

	def test_stripe_is_v2_gateway(self):
		from payments.utils import is_v2_gateway

		self.assertTrue(is_v2_gateway(GATEWAY))

	def test_map_remote_state(self):
		c = StripeController(GATEWAY, settings=None)
		self.assertEqual(c._map_remote_state({"type": "payment_intent.succeeded"}), SessionStates.PAID)
		self.assertEqual(c._map_remote_state({"type": "payment_intent.payment_failed"}), SessionStates.FAILED)
		self.assertEqual(c._map_remote_state({"type": "payment_intent.canceled"}), SessionStates.FAILED)
		self.assertEqual(c._map_remote_state({"type": "payment_intent.processing"}), SessionStates.PROCESSING)
		self.assertEqual(c._map_remote_state({"type": "charge.refunded"}), SessionStates.REFUNDED)
		self.assertEqual(
			c._map_remote_state(
				{"type": "checkout.session.completed", "data": {"object": {"payment_status": "paid"}}}
			),
			SessionStates.PAID,
		)
		self.assertEqual(
			c._map_remote_state(
				{"type": "checkout.session.completed", "data": {"object": {"payment_status": "unpaid"}}}
			),
			SessionStates.PROCESSING,
		)

	def test_initiate_creates_checkout_session_with_correlation_metadata(self):
		settings = MagicMock()
		settings.stripe.checkout.Session.create.return_value = {
			"id": "cs_test_1",
			"url": "https://checkout.stripe.test/x",
		}
		settings.get.return_value = None  # failure_redirect_url
		controller = StripeController(GATEWAY, settings=settings)

		psl = self._psl()
		tx = TxData(amount=50.0, currency="EUR", reference_doctype="User", reference_docname="Administrator")
		payload = controller._initiate(psl, tx)

		self.assertEqual(payload.gateway_reference, "cs_test_1")
		self.assertEqual(payload.redirect_url, "https://checkout.stripe.test/x")
		kwargs = settings.stripe.checkout.Session.create.call_args.kwargs
		self.assertEqual(kwargs["metadata"]["psl"], psl.correlation_id)
		self.assertEqual(kwargs["payment_intent_data"]["metadata"]["psl"], psl.correlation_id)
		self.assertEqual(kwargs["line_items"][0]["price_data"]["unit_amount"], 5000)

	def test_initiate_scales_the_amount_by_the_currency_exponent(self):
		# The yen has no minor unit, so a hardcoded × 100 would bill the payer a hundredfold.
		settings = MagicMock()
		settings.stripe.checkout.Session.create.return_value = {
			"id": "cs_test_2",
			"url": "https://checkout.stripe.test/y",
		}
		settings.get.return_value = None
		controller = StripeController(GATEWAY, settings=settings)

		tx = TxData(
			amount=500, currency="JPY", reference_doctype="User", reference_docname="Administrator"
		)
		controller._initiate(self._psl(), tx)

		kwargs = settings.stripe.checkout.Session.create.call_args.kwargs
		self.assertEqual(kwargs["line_items"][0]["price_data"]["unit_amount"], 500)

	def test_verify_webhook_signature(self):
		settings = MagicMock()
		settings.get_password.return_value = "whsec_x"
		controller = StripeController(GATEWAY, settings=settings)

		req = MagicMock()
		req.headers = {"Stripe-Signature": "sig"}
		req.get_data.return_value = b"{}"

		with patch("stripe.Webhook.construct_event", return_value={"ok": 1}):
			self.assertTrue(controller._verify_webhook_signature(req))
		with patch("stripe.Webhook.construct_event", side_effect=Exception("bad sig")):
			self.assertFalse(controller._verify_webhook_signature(req))

		settings.get_password.return_value = None
		self.assertFalse(controller._verify_webhook_signature(req))

	def test_find_session_log_by_correlation(self):
		psl = self._psl()
		controller = StripeController(GATEWAY, settings=None)
		event = {"data": {"object": {"metadata": {"psl": psl.correlation_id}}}}
		self.assertEqual(controller.find_session_log(event), psl.name)
		self.assertIsNone(
			controller.find_session_log({"data": {"object": {"metadata": {"psl": "nonexistent"}}}})
		)

	def test_fetch_payout_normalizes_balance_transactions(self):
		settings = MagicMock()
		settings.stripe.Payout.retrieve.return_value = {"currency": "eur"}
		settings.stripe.BalanceTransaction.list.return_value = {
			"data": [
				{"type": "charge", "amount": 10000, "fee": 300, "net": 9700, "source": {"id": "ch_1"}},
				{"type": "payout", "amount": -9700, "fee": 0, "net": -9700, "source": "po_1"},
			]
		}
		controller = StripeController(GATEWAY, settings=settings)
		data = controller._fetch_payout("po_test")

		self.assertEqual(data["gateway_payout_id"], "po_test")
		self.assertEqual(data["currency"], "EUR")
		# The payout balance transaction itself is excluded; only the charge maps to an item.
		self.assertEqual(len(data["items"]), 1)
		self.assertEqual(data["items"][0]["gateway_reference"], "ch_1")
		self.assertAlmostEqual(data["gross_amount"], 100.0)
		self.assertAlmostEqual(data["total_fees"], 3.0)
		self.assertAlmostEqual(data["net_amount"], 97.0)

	def test_fetch_payout_reads_amounts_in_the_payout_currency(self):
		# Dividing a zero-decimal payout by 100 would book a hundredth of what actually landed.
		settings = MagicMock()
		settings.stripe.Payout.retrieve.return_value = {"currency": "jpy"}
		settings.stripe.BalanceTransaction.list.return_value = {
			"data": [{"type": "charge", "amount": 10000, "fee": 300, "net": 9700, "source": {"id": "ch_1"}}]
		}
		controller = StripeController(GATEWAY, settings=settings)
		data = controller._fetch_payout("po_test")

		self.assertEqual(data["currency"], "JPY")
		self.assertAlmostEqual(data["gross_amount"], 10000.0)
		self.assertAlmostEqual(data["total_fees"], 300.0)
		self.assertAlmostEqual(data["net_amount"], 9700.0)

	def test_process_response_drives_session_to_paid(self):
		psl = self._psl(gateway_reference="cs_test_1")
		controller = StripeController(GATEWAY, settings=None)
		event = {
			"id": "evt_1",
			"type": "payment_intent.succeeded",
			"data": {"object": {"id": "pi_1", "metadata": {"psl": psl.correlation_id}}},
		}
		with patch.object(controller, "_reference_document", return_value=None):
			result = controller.process_response(psl, event, "webhook")

		psl.reload()
		self.assertEqual(psl.status, "Paid")
		self.assertTrue(psl.terminal)
		self.assertTrue(result.changed)

	# ---- payout ingestion -----------------------------------------------

	def test_charge_id_is_captured_from_payment_intent_succeeded(self):
		"""Stripe pays out against the charge (ch_…), not the Checkout Session (cs_…) the session
		holds — so the charge id has to be recorded when the payment settles."""
		psl = self._psl(gateway_reference="cs_test_1")
		controller = StripeController(GATEWAY, settings=None)
		event = {
			"id": "evt_1",
			"type": "payment_intent.succeeded",
			"data": {
				"object": {
					"id": "pi_1",
					"latest_charge": "ch_1",
					"metadata": {"psl": psl.correlation_id},
				}
			},
		}
		with patch.object(controller, "_reference_document", return_value=None):
			controller.process_response(psl, event, "webhook")

		psl.reload()
		# gateway_reference stays the Checkout Session: the reconciler resolves the intent through it.
		self.assertEqual(psl.gateway_reference, "cs_test_1")
		self.assertEqual(psl.gateway_charge_id, "ch_1")

	def test_payout_item_matches_session_by_charge_id(self):
		"""The regression this whole change exists for: a payout item keyed on ch_… must find the
		session, whose gateway_reference is cs_…. Without it the clearing account never nets to zero."""
		from payments.payouts import _match_psl

		psl = self._psl(gateway_reference="cs_test_1", gateway_charge_id="ch_1")

		self.assertEqual(_match_psl("ch_1"), psl.name)
		self.assertEqual(_match_psl("cs_test_1"), psl.name)
		self.assertIsNone(_match_psl("ch_unknown"))

	def test_sync_payouts_submits_each_payout_without_double_booking(self):
		"""Regression for #39: sync_payouts must only submit each payout, never book the entry itself."""
		settings = MagicMock()
		settings.stripe.Payout.list.return_value = {"data": [{"id": "po_1"}, {"id": "po_2"}]}
		controller = StripeController(GATEWAY, settings=settings)

		submitted, booked = [], []

		def fake_get_doc(doctype, name):
			doc = frappe._dict(name=name, docstatus=0)
			doc.submit = lambda: submitted.append(name)
			return doc

		with (
			patch.object(controller, "_fetch_payout", side_effect=lambda pid: {"gateway_payout_id": pid}),
			patch(
				"payments.payouts.create_payout_from_data",
				side_effect=lambda gw, data: data["gateway_payout_id"],
			),
			patch("payments.payouts.book_payout_journal_entry", side_effect=lambda p: booked.append(p.name)),
			patch("frappe.get_doc", side_effect=fake_get_doc),
			patch("frappe.db.exists", return_value=False),
		):
			controller.sync_payouts()

		self.assertEqual(submitted, ["po_1", "po_2"])
		self.assertEqual(booked, [])  # booking is on_submit's responsibility, not sync_payouts'

	def test_sync_payouts_skips_already_booked(self):
		settings = MagicMock()
		settings.stripe.Payout.list.return_value = {"data": [{"id": "po_1"}]}
		controller = StripeController(GATEWAY, settings=settings)

		with (
			patch.object(controller, "_fetch_payout") as fetch,
			patch("frappe.db.exists", return_value=True),  # already submitted
		):
			controller.sync_payouts()

		fetch.assert_not_called()

	def test_fetch_payout_sets_payout_date_from_arrival(self):
		settings = MagicMock()
		settings.stripe.Payout.retrieve.return_value = {"currency": "eur", "arrival_date": 1700000000}
		settings.stripe.BalanceTransaction.list.return_value = {"data": []}
		controller = StripeController(GATEWAY, settings=settings)

		data = controller._fetch_payout("po_test")
		self.assertIsNotNone(data["payout_date"])

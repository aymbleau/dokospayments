# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from payments.payment_gateways.doctype.paypal_settings.paypal_controller import PayPalController
from payments.types import FlowType, SessionStates, TxData

GATEWAY = "_Test PayPal V2"


class TestPayPalController(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not frappe.db.exists("Payment Gateway", GATEWAY):
			frappe.get_doc(
				{"doctype": "Payment Gateway", "gateway": GATEWAY, "gateway_settings": "PayPal Settings"}
			).insert(ignore_permissions=True)

	def setUp(self):
		frappe.db.delete("Payment Session Log Line")
		frappe.db.delete("Payment Session Log")

	def _psl(self, **kwargs):
		psl = frappe.new_doc("Payment Session Log")
		psl.payment_gateway = GATEWAY
		psl.amount = 100
		psl.currency = "EUR"
		for k, v in kwargs.items():
			setattr(psl, k, v)
		psl.insert(ignore_permissions=True)
		return psl

	def _controller(self, api=None):
		controller = PayPalController(GATEWAY, settings=MagicMock())
		controller._api = api or MagicMock()
		return controller

	def test_paypal_is_v2_gateway(self):
		from payments.utils import is_v2_gateway

		self.assertTrue(is_v2_gateway(GATEWAY))

	# ---- initiate --------------------------------------------------------

	def test_initiate_creates_order_carrying_the_correlation_id(self):
		api = MagicMock()
		api.create_order.return_value = {
			"id": "ORDER-1",
			"links": [{"rel": "approve", "href": "https://paypal.test/approve"}],
		}
		controller = self._controller(api)
		psl = self._psl()

		payload = controller._initiate(
			psl,
			TxData(
				amount=100,
				currency="EUR",
				reference_doctype="Payment Request",
				reference_docname="PR-1",
			),
		)

		self.assertEqual(payload.gateway_reference, "ORDER-1")
		self.assertEqual(payload.redirect_url, "https://paypal.test/approve")
		# custom_id is what lets every later event find this session, whatever object id it names.
		self.assertEqual(api.create_order.call_args.kwargs["correlation_id"], psl.correlation_id)

	def test_zero_amount_is_a_mandate_setup(self):
		controller = self._controller()
		self.assertTrue(controller._should_have_mandate({"amount": 0}))
		self.assertFalse(controller._should_have_mandate({"amount": 100}))

	def test_initiate_creates_a_subscription_for_a_mandate_flow(self):
		api = MagicMock()
		api.create_subscription.return_value = {
			"id": "SUB-1",
			"links": [{"rel": "approve", "href": "https://paypal.test/subscribe"}],
		}
		controller = self._controller(api)
		psl = self._psl(flow_type=FlowType.MANDATE_SETUP.value)

		payload = controller._initiate(
			psl,
			TxData(amount=0, currency="EUR", reference_doctype="Payment Request", reference_docname="PR-1"),
		)

		api.create_order.assert_not_called()
		self.assertEqual(payload.gateway_reference, "SUB-1")
		self.assertEqual(payload.redirect_url, "https://paypal.test/subscribe")

	# ---- capture ---------------------------------------------------------

	def _completed_capture(self):
		return {
			"id": "ORDER-1",
			"status": "COMPLETED",
			"purchase_units": [{"payments": {"captures": [{"id": "CAPTURE-1"}]}}],
		}

	def test_capture_settles_the_session_and_records_the_capture_id(self):
		api = MagicMock()
		api.capture_order.return_value = self._completed_capture()
		controller = self._controller(api)
		psl = self._psl(gateway_reference="ORDER-1")

		with patch.object(controller, "_reference_document", return_value=None):
			proceeded = controller.capture(psl)

		psl.reload()
		self.assertEqual(psl.status, "Paid")
		# Fees are reported against the capture, not the order — so that is what we must keep.
		self.assertEqual(psl.gateway_charge_id, "CAPTURE-1")
		self.assertEqual(proceeded.redirect_to, "/payment-success")

	def test_capture_is_skipped_once_the_session_is_terminal(self):
		"""The webhook usually wins the race with the return page. Capturing again would double-charge."""
		api = MagicMock()
		api.capture_order.return_value = self._completed_capture()
		controller = self._controller(api)
		psl = self._psl(gateway_reference="ORDER-1")

		with patch.object(controller, "_reference_document", return_value=None):
			controller.capture(psl)
			psl.reload()
			controller.capture(psl)

		self.assertEqual(api.capture_order.call_count, 1)

	# ---- webhooks --------------------------------------------------------

	def test_map_remote_state(self):
		c = self._controller()
		self.assertEqual(c._map_remote_state({"event_type": "PAYMENT.CAPTURE.COMPLETED"}), SessionStates.PAID)
		self.assertEqual(c._map_remote_state({"event_type": "PAYMENT.CAPTURE.DENIED"}), SessionStates.FAILED)
		self.assertEqual(
			c._map_remote_state({"event_type": "PAYMENT.CAPTURE.REFUNDED"}), SessionStates.REFUNDED
		)
		self.assertEqual(
			c._map_remote_state({"event_type": "BILLING.SUBSCRIPTION.ACTIVATED"}), SessionStates.PAID
		)
		self.assertEqual(c._map_remote_state({"event_type": "SOMETHING.ELSE"}), SessionStates.PROCESSING)

	def test_find_session_log_by_custom_id_in_every_event_shape(self):
		psl = self._psl(gateway_reference="ORDER-1")
		controller = self._controller()
		cid = psl.correlation_id

		# An order, its capture and its refund all have DIFFERENT ids — only custom_id is stable.
		shapes = [
			{"resource": {"custom_id": cid}},
			{"resource": {"purchase_units": [{"custom_id": cid}]}},
			{"resource": {"supplementary_data": {"related_ids": {"custom_id": cid}}}},
		]
		for event in shapes:
			self.assertEqual(controller.find_session_log(event), psl.name, f"failed for {event}")

	def test_unverifiable_webhook_is_rejected(self):
		"""An event we cannot authenticate is never treated as genuine."""
		settings = MagicMock()
		settings.get.return_value = None  # no webhook_id configured
		controller = PayPalController(GATEWAY, settings=settings)

		request = MagicMock()
		request.headers = {}
		request.get_data.return_value = "{}"
		self.assertFalse(controller._verify_webhook_signature(request))

	# ---- reconciler ------------------------------------------------------

	def test_fetch_remote_state_polls_the_order(self):
		api = MagicMock()
		api.get_order.return_value = {"id": "ORDER-1", "status": "COMPLETED"}
		controller = self._controller(api)
		psl = self._psl(gateway_reference="ORDER-1")

		state, payload = controller._fetch_remote_state(psl)
		self.assertEqual(state, SessionStates.PAID)
		self.assertTrue(payload["_polled"])

	def test_fetch_remote_state_polls_the_subscription_for_a_mandate(self):
		api = MagicMock()
		api.get_subscription.return_value = {"id": "SUB-1", "status": "ACTIVE"}
		controller = self._controller(api)
		psl = self._psl(gateway_reference="SUB-1", flow_type=FlowType.MANDATE_SETUP.value)

		state, _payload = controller._fetch_remote_state(psl)
		api.get_order.assert_not_called()
		self.assertEqual(state, SessionStates.PAID)

	# ---- payouts ---------------------------------------------------------

	def test_fetch_payout_reads_settled_fees_from_transaction_search(self):
		api = MagicMock()
		api.search_transactions.return_value = {
			"transaction_details": [
				{
					"transaction_info": {
						"transaction_id": "TXN-1",
						"transaction_amount": {"value": "100.00", "currency_code": "EUR"},
						"fee_amount": {"value": "-3.40"},
					}
				},
				{  # a refund/withdrawal is not a payout item
					"transaction_info": {
						"transaction_id": "TXN-2",
						"transaction_amount": {"value": "-50.00", "currency_code": "EUR"},
						"fee_amount": {"value": "0"},
					}
				},
			]
		}
		controller = self._controller(api)
		data = controller._fetch_payout("2026-07-01")

		self.assertEqual(data["gateway_payout_id"], "2026-07-01")
		self.assertEqual(data["currency"], "EUR")
		self.assertEqual(len(data["items"]), 1)
		self.assertEqual(data["items"][0]["gateway_reference"], "TXN-1")
		# PayPal reports the fee as negative (money out); it books as a positive cost.
		self.assertAlmostEqual(data["items"][0]["fee_amount"], 3.40)
		self.assertAlmostEqual(data["items"][0]["net_amount"], 96.60)
		self.assertAlmostEqual(data["total_fees"], 3.40)

	def test_sync_payouts_submits_without_double_booking(self):
		"""Regression for #39: sync_payouts must only submit the payout, never book the entry itself."""
		controller = self._controller()

		submitted, booked = [], []

		def fake_get_doc(doctype, name):
			doc = frappe._dict(name=name, docstatus=0)
			doc.submit = lambda: submitted.append(name)
			return doc

		with (
			patch.object(
				controller, "_fetch_payout", return_value={"items": [{"gateway_reference": "TXN-1"}]}
			),
			patch("payments.payouts.create_payout_from_data", return_value="PAYOUT-1"),
			patch("payments.payouts.book_payout_journal_entry", side_effect=lambda p: booked.append(p.name)),
			patch("frappe.get_doc", side_effect=fake_get_doc),
			patch("frappe.db.exists", return_value=False),
		):
			controller.sync_payouts()

		self.assertEqual(submitted, ["PAYOUT-1"])
		self.assertEqual(booked, [])  # booking is on_submit's responsibility, not sync_payouts'

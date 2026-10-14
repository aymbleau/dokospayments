# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from payments.payment_gateways.doctype.braintree_settings.braintree_controller import BraintreeController
from payments.types import SessionStates

GATEWAY = "_Test Braintree V2"


class TestBraintreeController(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not frappe.db.exists("Payment Gateway", GATEWAY):
			frappe.get_doc(
				{"doctype": "Payment Gateway", "gateway": GATEWAY, "gateway_settings": "Braintree Settings"}
			).insert(ignore_permissions=True)

	def setUp(self):
		frappe.db.delete("Payment Session Log Line")
		frappe.db.delete("Payment Session Log")

	def _psl(self, **kwargs):
		psl = frappe.new_doc("Payment Session Log")
		psl.payment_gateway = GATEWAY
		psl.amount = 100
		for k, v in kwargs.items():
			setattr(psl, k, v)
		psl.insert(ignore_permissions=True)
		return psl

	def test_is_v2_gateway(self):
		from payments.utils import is_v2_gateway

		self.assertTrue(is_v2_gateway(GATEWAY))

	def test_map_remote_state(self):
		c = BraintreeController(GATEWAY, settings=None)
		self.assertEqual(c._map_remote_state({"status": "settled"}), SessionStates.PAID)
		self.assertEqual(c._map_remote_state({"status": "submitted_for_settlement"}), SessionStates.PAID)
		self.assertEqual(c._map_remote_state({"status": "processor_declined"}), SessionStates.FAILED)
		self.assertEqual(c._map_remote_state({"status": "settlement_pending"}), SessionStates.PROCESSING)

	def test_no_webhooks(self):
		c = BraintreeController(GATEWAY, settings=MagicMock())
		self.assertFalse(c._verify_webhook_signature(MagicMock()))
		with self.assertRaises(NotImplementedError):
			c._parse_webhook_event(MagicMock())

	def _controller_with_successful_sale(self):
		settings = MagicMock()
		settings.merchant_account.id = "ma_1"
		result = MagicMock()
		result.is_success = True
		result.transaction.id = "txn_1"
		settings.gateway.transaction.sale.return_value = result
		return BraintreeController(GATEWAY, settings=settings), settings

	def test_process_sale_charges_and_settles(self):
		controller, settings = self._controller_with_successful_sale()
		psl = self._psl()
		with patch.object(controller, "_reference_document", return_value=None):
			controller.process_sale(psl, "nonce_abc")

		psl.reload()
		self.assertEqual(psl.status, "Paid")
		self.assertEqual(psl.gateway_reference, "txn_1")
		# order_id was set to the correlation id for gateway-side dedup.
		self.assertEqual(settings.gateway.transaction.sale.call_args.args[0]["order_id"], psl.correlation_id)

	def test_process_sale_is_idempotent(self):
		controller, settings = self._controller_with_successful_sale()
		psl = self._psl()
		with patch.object(controller, "_reference_document", return_value=None):
			controller.process_sale(psl, "nonce_abc")
			psl.reload()
			# A page refresh / double submit must NOT charge again.
			controller.process_sale(psl, "nonce_abc")

		self.assertEqual(settings.gateway.transaction.sale.call_count, 1)

	def test_process_sale_failure(self):
		settings = MagicMock()
		settings.merchant_account.id = "ma_1"
		result = MagicMock()
		result.is_success = False
		result.transaction = None
		settings.gateway.transaction.sale.return_value = result
		controller = BraintreeController(GATEWAY, settings=settings)

		psl = self._psl()
		with patch.object(controller, "_reference_document", return_value=None):
			controller.process_sale(psl, "bad_nonce")

		psl.reload()
		self.assertEqual(psl.status, "Failed")

	# ---- Checkout return page (v2) ---------------------------------------

	def test_return_page_context_comes_from_the_session(self):
		"""The checkout page is rendered from the Payment Session Log, so the amount cannot be
		tampered with via the query string the way the v1 page allowed."""
		from payments.templates.pages.braintree_checkout import set_v2_context

		psl = self._psl(amount=250, currency="EUR", tx_data=frappe.as_json({"payer_email": "a@b.c"}))
		settings = MagicMock()
		settings.generate_token.return_value = "tok_1"
		settings.get.return_value = None

		context = frappe._dict()
		controller = BraintreeController(GATEWAY, settings=settings)
		with patch("payments.controllers.PaymentController.for_gateway", return_value=controller):
			set_v2_context(context, psl.correlation_id)

		self.assertEqual(context.psl, psl.correlation_id)
		self.assertEqual(context.amount, 250)
		self.assertEqual(context.currency, "EUR")
		self.assertEqual(context.client_token, "tok_1")
		self.assertEqual(context.payer_email, "a@b.c")

	def test_make_payment_v2_charges_the_session(self):
		from payments.templates.pages.braintree_checkout import make_payment_v2

		controller, settings = self._controller_with_successful_sale()
		psl = self._psl()

		with (
			patch("payments.controllers.PaymentController.for_gateway", return_value=controller),
			patch.object(controller, "_reference_document", return_value=None),
		):
			result = make_payment_v2(psl=psl.correlation_id, nonce="nonce_abc")

		psl.reload()
		self.assertEqual(psl.status, "Paid")
		self.assertEqual(psl.gateway_reference, "txn_1")
		self.assertEqual(result["redirect_to"], "/payment-success")

	def test_make_payment_v2_refuses_to_double_charge(self):
		"""Re-POSTing the return page (refresh / double submit) must not charge twice."""
		from payments.templates.pages.braintree_checkout import make_payment_v2

		controller, settings = self._controller_with_successful_sale()
		psl = self._psl()

		with (
			patch("payments.controllers.PaymentController.for_gateway", return_value=controller),
			patch.object(controller, "_reference_document", return_value=None),
		):
			make_payment_v2(psl=psl.correlation_id, nonce="nonce_abc")
			make_payment_v2(psl=psl.correlation_id, nonce="nonce_abc")

		self.assertEqual(settings.gateway.transaction.sale.call_count, 1)

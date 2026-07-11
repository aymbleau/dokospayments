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

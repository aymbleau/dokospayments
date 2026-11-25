# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from payments.payment_gateways.doctype.stancer_settings.stancer_controller import StancerController
from payments.types import SessionStates, TxData

GATEWAY = "_Test Stancer V2"


class TestStancerController(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not frappe.db.exists("Payment Gateway", GATEWAY):
			frappe.get_doc(
				{"doctype": "Payment Gateway", "gateway": GATEWAY, "gateway_settings": "Stancer Settings"}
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

	def test_is_v2_gateway(self):
		from payments.utils import is_v2_gateway

		self.assertTrue(is_v2_gateway(GATEWAY))

	def test_map_remote_state(self):
		c = StancerController(GATEWAY, settings=None)
		self.assertEqual(
			c._map_remote_state({"data": {"object": {"status": "captured"}}}), SessionStates.PAID
		)
		self.assertEqual(
			c._map_remote_state({"data": {"object": {"status": "refused"}}}), SessionStates.FAILED
		)
		self.assertEqual(
			c._map_remote_state({"data": {"object": {"status": "authorized"}}}), SessionStates.PROCESSING
		)

	def test_initiate_creates_payment_intent(self):
		settings = MagicMock()
		settings.get_payment_intents_api.return_value.create.return_value = {
			"id": "pi_test_1",
			"url": "https://pay.stancer.test/x",
		}
		settings.get_payment_methods.return_value = ["card", "sepa"]
		controller = StancerController(GATEWAY, settings=settings)

		psl = self._psl()
		tx = TxData(amount=50.0, currency="EUR", reference_doctype="User", reference_docname="Administrator")
		with patch(
			"payments.payment_gateways.doctype.stancer_settings.stancer_controller.get_url",
			side_effect=lambda u: "https://site.test" + u,
		):
			payload = controller._initiate(psl, tx)

		self.assertEqual(payload.gateway_reference, "pi_test_1")
		self.assertEqual(payload.redirect_url, "https://pay.stancer.test/x")
		intent = settings.get_payment_intents_api.return_value.create.call_args.kwargs["data"]
		self.assertEqual(intent["order_id"], psl.correlation_id)
		self.assertEqual(intent["amount"], 5000)

	def test_verify_webhook_signature(self):
		from payments.payment_gateways.doctype.stancer_settings import compute

		secret = "a3f1" * 16
		raw = b'{"id":"evt_1","data":{"object":{"id":"paym_1"}}}'
		now = datetime.now(tz=timezone.utc)
		signature = f"t={int(now.timestamp())},v1={compute(secret, raw, now)}"

		settings = MagicMock()
		settings.get_password.return_value = secret
		controller = StancerController(GATEWAY, settings=settings)

		req = MagicMock()
		req.headers = {"Stancer-Signature": signature}
		req.get_data.return_value = raw
		self.assertTrue(controller._verify_webhook_signature(req))

		req.get_data.return_value = raw + b" "  # tampered body
		self.assertFalse(controller._verify_webhook_signature(req))

	def test_find_session_log_by_order_id(self):
		psl = self._psl()
		controller = StancerController(GATEWAY, settings=None)
		event = {"data": {"object": {"order_id": psl.correlation_id}}}
		self.assertEqual(controller.find_session_log(event), psl.name)

	def test_process_response_drives_to_paid(self):
		psl = self._psl(gateway_reference="pi_test_1")
		controller = StancerController(GATEWAY, settings=None)
		event = {
			"id": "evt_1",
			"data": {"object": {"id": "paym_1", "order_id": psl.correlation_id, "status": "captured"}},
		}
		with patch.object(controller, "_reference_document", return_value=None):
			controller.process_response(psl, event, "webhook")

		psl.reload()
		self.assertEqual(psl.status, "Paid")
		self.assertTrue(psl.terminal)

	def test_poll_keeps_the_refusal_code(self):
		psl = self._psl(gateway_reference="paym_refused")
		settings = MagicMock()
		settings.get_processed_payment.return_value = {"id": "paym_refused", "status": "refused", "response": "51"}
		controller = StancerController(GATEWAY, settings=settings)

		state, payload = controller._fetch_remote_state(psl)

		self.assertEqual(state, SessionStates.FAILED)
		self.assertEqual(payload["response"], "51")

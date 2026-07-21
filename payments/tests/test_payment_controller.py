# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from payments.controllers import PaymentController
from payments.types import RemoteServerInitiationPayload, SessionStates

TEST_GATEWAY = "_Test V2 Gateway"


class _FakeController(PaymentController):
	"""Minimal in-memory gateway adapter for exercising the base orchestration."""

	def _initiate(self, psl, tx_data):
		return RemoteServerInitiationPayload(gateway_reference="gw_ref_123", raw={"ok": True})

	def _start(self, psl):
		return "https://example.test/checkout"

	def _map_remote_state(self, decoded):
		return SessionStates((decoded or {}).get("state", "Processing"))

	def _render_failure_message(self, psl):
		return "declined"


class _FormBodyController(_FakeController):
	"""A gateway whose notifications are form-encoded rather than JSON (like Lyra's IPN)."""

	seen_decoded = None

	def _decode_webhook_body(self, raw_body):
		from urllib.parse import parse_qs

		return {k: v[0] for k, v in parse_qs(raw_body or "").items()}

	def find_session_log(self, decoded):
		type(self).seen_decoded = decoded
		return None


def _fake_for_gateway(gateway):
	return _FakeController(gateway, settings=None)


class TestPaymentControllerAndV2Detection(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not frappe.db.exists("Payment Gateway", TEST_GATEWAY):
			# Use a settings doctype with NO registered v2 controller (Razorpay stays v1) so this
			# gateway is v1 by default; Stripe Settings is now registered and would read as v2.
			frappe.get_doc(
				{
					"doctype": "Payment Gateway",
					"gateway": TEST_GATEWAY,
					"gateway_settings": "Razorpay Settings",
				}
			).insert(ignore_permissions=True)

	def setUp(self):
		frappe.db.delete("Payment Session Log Line")
		frappe.db.delete("Payment Session Log")

	# ---- is_v2_gateway --------------------------------------------------
	def test_is_v2_gateway_false_for_empty(self):
		from payments.utils import is_v2_gateway

		self.assertFalse(is_v2_gateway(None))
		self.assertFalse(is_v2_gateway(""))

	def test_is_v2_gateway_false_without_registered_controller(self):
		from payments.utils import is_v2_gateway

		# No payment_v2_controllers hook entry exists yet, so every real gateway is still v1.
		self.assertFalse(is_v2_gateway(TEST_GATEWAY))

	def test_is_v2_gateway_true_when_controller_registered(self):
		from payments.utils import is_v2_gateway

		with patch("frappe.get_hooks", return_value={"Razorpay Settings": ["some.dotted.Controller"]}):
			self.assertTrue(is_v2_gateway(TEST_GATEWAY))

	# ---- initiate / get_payment_url ------------------------------------
	def test_initiate_creates_session_log(self):
		tx_data = frappe._dict(
			{
				"amount": 100.0,
				"currency": "EUR",
				"reference_doctype": "User",
				"reference_docname": "Administrator",
				"payer_contact": {},
				"payer_address": {},
				"loyalty_points": None,
				"discount_amount": None,
			}
		)
		with patch.object(PaymentController, "for_gateway", staticmethod(_fake_for_gateway)):
			controller, psl_name = PaymentController.initiate(tx_data, TEST_GATEWAY)

		psl = frappe.get_doc("Payment Session Log", psl_name)
		self.assertEqual(psl.status, "Initiated")
		self.assertEqual(psl.gateway_reference, "gw_ref_123")
		self.assertEqual(psl.amount, 100.0)
		self.assertEqual(psl.currency, "EUR")
		self.assertTrue(psl.correlation_id)

		with patch.object(PaymentController, "for_gateway", staticmethod(_fake_for_gateway)):
			url = PaymentController.get_payment_url(psl_name)
		self.assertEqual(url, "https://example.test/checkout")
		psl.reload()
		self.assertEqual(psl.status, "Started")

	# ---- single Payment Entry guard ------------------------------------
	def test_on_paid_creates_payment_entry_only_once(self):
		psl = frappe.new_doc("Payment Session Log")
		psl.reference_doctype = "User"
		psl.reference_docname = "Administrator"
		psl.insert(ignore_permissions=True)
		psl.transition("Paid")

		controller = _FakeController(TEST_GATEWAY, settings=None)

		calls = {"n": 0}

		class _Ref:
			def on_payment_paid(self, _psl):
				calls["n"] += 1
				return "PE-TEST-0001"

		with patch.object(controller, "_reference_document", return_value=_Ref()):
			controller.on_paid(psl)
			psl.reload()
			self.assertEqual(psl.payment_entry, "PE-TEST-0001")
			# Second delivery (e.g. webhook after redirect) must not create another PE.
			controller.on_paid(psl)

		self.assertEqual(calls["n"], 1)

	# ---- webhook body decoding seam ------------------------------------
	def test_decode_webhook_body_defaults_to_json(self):
		controller = _FakeController(TEST_GATEWAY, settings=None)
		self.assertEqual(controller._decode_webhook_body('{"a": 1}'), {"a": 1})
		# Empty / missing bodies decode to an empty object rather than raising.
		self.assertEqual(controller._decode_webhook_body(""), {})
		self.assertEqual(controller._decode_webhook_body(None), {})

	def test_process_uses_controller_decode_for_non_json_body(self):
		"""``process`` must decode through the controller, not a hard-coded JSON parse.

		A form-encoded body (Lyra's IPN shape) would make ``frappe.parse_json`` raise; the seam lets
		the gateway decode it. This guards the ``webhooks.process`` change against regressing to a
		hard-coded ``frappe.parse_json(raw_body)``.
		"""
		from payments import webhooks

		_FormBodyController.seen_decoded = None
		log = frappe.get_doc(
			{
				"doctype": "Payment Webhook Log",
				"gateway": TEST_GATEWAY,
				"status": "Received",
				"raw_body": "kr-answer=%7B%22orderStatus%22%3A%22PAID%22%7D&kr-hash=abc123",
			}
		).insert(ignore_permissions=True)

		with patch.object(
			PaymentController, "for_gateway", staticmethod(lambda gw: _FormBodyController(gw, settings=None))
		):
			webhooks.process(log.name)

		self.assertEqual(
			_FormBodyController.seen_decoded,
			{"kr-answer": '{"orderStatus":"PAID"}', "kr-hash": "abc123"},
		)

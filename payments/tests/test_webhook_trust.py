# Copyright (c) 2026, Dokos SAS and contributors
# For license information, please see license.txt

"""The webhook ingress' three trust outcomes: signed, unverified, rejected.

The one that matters is *unverified*: a gateway that cannot sign its events (HelloAsso only issues
signing keys to partner accounts) still gets its webhooks delivered, but the body is never read for
state — it only identifies the session, and the state is then re-fetched from the gateway's API. These
tests pin that down, because the whole security argument for accepting an unsigned webhook rests on it.
"""

from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from payments import webhooks
from payments.controllers import PaymentController
from payments.types import RemoteServerInitiationPayload, SessionStates

GATEWAY = "_Test Trust Gateway"


class _SignlessController(PaymentController):
	"""A gateway that cannot sign — its events are only ever hints."""

	# What a forged body claims. If the ingress ever believes it, these tests fail.
	FORGED_STATE = SessionStates.PAID
	# What the gateway's API actually says.
	TRUE_STATE = SessionStates.FAILED

	def _initiate(self, psl, tx_data):
		return RemoteServerInitiationPayload(gateway_reference="gw_1", raw={})

	def _verify_webhook_signature(self, request):
		return False

	def _accept_unsigned_webhook(self, request):
		return True

	def _parse_webhook_event(self, request):
		event = frappe.parse_json(request.get_data(as_text=True))
		return event.get("id"), event.get("ref"), event

	def find_session_log(self, decoded):
		return frappe.db.get_value("Payment Session Log", {"gateway_reference": (decoded or {}).get("ref")})

	def _map_remote_state(self, decoded):
		# This is the body talking. It must not be trusted on the unverified path.
		return self.FORGED_STATE

	def _fetch_remote_state(self, psl):
		return self.TRUE_STATE, {"_polled": True}


class _StrictController(_SignlessController):
	"""A gateway that CAN sign, so an unsigned event is an attack."""

	def _accept_unsigned_webhook(self, request):
		return False


class TestWebhookTrust(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not frappe.db.exists("Payment Gateway", GATEWAY):
			frappe.get_doc(
				{"doctype": "Payment Gateway", "gateway": GATEWAY, "gateway_settings": "Razorpay Settings"}
			).insert(ignore_permissions=True)

	def setUp(self):
		frappe.db.delete("Payment Webhook Log")
		frappe.db.delete("Payment Session Log Line")
		frappe.db.delete("Payment Session Log")

	def _psl(self):
		psl = frappe.new_doc("Payment Session Log")
		psl.payment_gateway = GATEWAY
		psl.gateway_reference = "gw_1"
		psl.insert(ignore_permissions=True)
		return psl

	def _request(self, body):
		request = MagicMock()
		request.headers = {}
		request.get_data.side_effect = lambda as_text=False: (
			frappe.as_json(body) if as_text else frappe.as_json(body).encode()
		)
		return request

	# ---- ingress ---------------------------------------------------------
	def test_unsigned_event_is_queued_as_unverified(self):
		controller = _SignlessController(GATEWAY, settings=None)
		body = {"id": "evt_1", "ref": "gw_1"}

		with (
			patch.object(PaymentController, "for_gateway", return_value=controller),
			patch("frappe.request", self._request(body)),
			patch("frappe.enqueue") as enqueue,
		):
			result = webhooks.handle(GATEWAY)

		self.assertEqual(result["status"], "queued-unverified")
		self.assertFalse(enqueue.call_args.kwargs["trusted"])

		log = frappe.get_doc("Payment Webhook Log", {"event_id": "evt_1"})
		self.assertEqual(log.status, "Unverified")
		self.assertFalse(log.signature_valid)

	def test_unsigned_event_is_rejected_when_the_gateway_can_sign(self):
		controller = _StrictController(GATEWAY, settings=None)
		body = {"id": "evt_2", "ref": "gw_1"}

		with (
			patch.object(PaymentController, "for_gateway", return_value=controller),
			patch("frappe.request", self._request(body)),
		):
			self.assertRaises(frappe.PermissionError, webhooks.handle, GATEWAY)

		log = frappe.get_doc("Payment Webhook Log", {"gateway": GATEWAY})
		self.assertEqual(log.status, "Rejected")

	# ---- processing ------------------------------------------------------
	def test_untrusted_event_takes_its_state_from_the_api_not_the_body(self):
		psl = self._psl()
		controller = _SignlessController(GATEWAY, settings=None)

		log = frappe.get_doc(
			{
				"doctype": "Payment Webhook Log",
				"gateway": GATEWAY,
				"status": "Unverified",
				"raw_body": frappe.as_json({"id": "evt_3", "ref": "gw_1"}),
			}
		).insert(ignore_permissions=True)

		with patch.object(PaymentController, "for_gateway", return_value=controller):
			webhooks.process(log.name, trusted=False)

		psl.reload()
		# The body said Paid. The API said Failed. The API wins — that is the whole point.
		self.assertEqual(psl.status, SessionStates.FAILED.value)

	def test_trusted_event_does_take_its_state_from_the_body(self):
		psl = self._psl()
		controller = _SignlessController(GATEWAY, settings=None)

		log = frappe.get_doc(
			{
				"doctype": "Payment Webhook Log",
				"gateway": GATEWAY,
				"status": "Received",
				"raw_body": frappe.as_json({"id": "evt_4", "ref": "gw_1"}),
			}
		).insert(ignore_permissions=True)

		with patch.object(PaymentController, "for_gateway", return_value=controller):
			webhooks.process(log.name, trusted=True)

		psl.reload()
		self.assertEqual(psl.status, SessionStates.PAID.value)

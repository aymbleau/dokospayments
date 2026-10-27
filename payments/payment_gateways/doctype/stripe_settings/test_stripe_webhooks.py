# Copyright (c) 2026, Dokos SAS and Contributors
# See license.txt

"""The v1 Stripe webhook endpoint must refuse any event whose signature does not verify."""

import hashlib
import hmac
import json
import time
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from payments.payment_gateways.doctype.stripe_settings import webhooks

ACCOUNT = "_test_webhook_signature"
SECRET = "whsec_test_signature"
CREATE_LOG = "payments.payment_gateways.doctype.stripe_settings.create_new_integration_log"


class TestStripeWebhookSignature(FrappeTestCase):
	def setUp(self):
		self.secret = SECRET
		settings = MagicMock()
		settings.get_password.side_effect = lambda fieldname, raise_exception=True: (
			self.secret if fieldname == "webhook_secret_key" else None
		)
		for target, value in (("frappe.get_doc", settings), ("frappe.db.exists", True)):
			patcher = patch(target, return_value=value)
			patcher.start()
			self.addCleanup(patcher.stop)
		frappe.response.http_status_code = None

	def test_signed_event_is_queued(self):
		body, headers = _signed(_event(), SECRET)
		with (
			patch("frappe.request", _request(body, headers)),
			patch("frappe.enqueue") as enqueue,
			patch(CREATE_LOG, return_value=frappe._dict(name="_test-ir")) as create_log,
		):
			webhooks()

		self.assertEqual(create_log.call_args.args[0].id, "evt_test_signature")
		enqueue.assert_called_once()
		self.assertEqual(frappe.response.http_status_code, 200)

	def test_unsigned_event_is_refused(self):
		self._assert_refused(json.dumps(_event()).encode(), {})

	def test_forged_signature_is_refused(self):
		body, headers = _signed(_event(), "whsec_attacker")
		self._assert_refused(body, headers)

	def test_tampered_body_is_refused(self):
		_body, headers = _signed(_event(), SECRET)
		self._assert_refused(json.dumps(_event(amount=1)).encode(), headers)

	def test_account_without_secret_fails_closed(self):
		self.secret = None
		body, headers = _signed(_event(), SECRET)
		with patch("frappe.log_error") as log_error:
			self._assert_refused(body, headers)
		log_error.assert_called_once()

	def _assert_refused(self, body, headers):
		with (
			patch("frappe.request", _request(body, headers)),
			patch("frappe.enqueue") as enqueue,
			patch(CREATE_LOG) as create_log,
		):
			webhooks()

		enqueue.assert_not_called()
		create_log.assert_not_called()
		self.assertEqual(frappe.response.http_status_code, 400)


def _event(amount=4680):
	return {
		"id": "evt_test_signature",
		"object": "event",
		"type": "payment_intent.succeeded",
		"data": {"object": {"id": "pi_test_signature", "object": "payment_intent", "amount": amount}},
	}


def _signed(payload, secret):
	body = json.dumps(payload).encode()
	timestamp = int(time.time())
	signature = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
	return body, {"Stripe-Signature": f"t={timestamp},v1={signature}"}


def _request(body, headers):
	request = MagicMock()
	request.headers = headers
	request.query_string = f"account={ACCOUNT}".encode()
	request.get_data.return_value = body
	return request

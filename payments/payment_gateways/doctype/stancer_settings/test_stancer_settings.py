# Copyright (c) 2024, Frappe Technologies and Contributors
# For license information, please see license.txt

from unittest.mock import patch

import frappe
from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
from frappe.utils.make_random import get_random

from payments.payment_gateways.doctype.stancer_settings.api import (
	StancerCustomersAPI,
	StancerPaymentIntentsAPI,
	StancerPaymentsAPI,
)
from payments.tests.utils import PaymentsTestSuite


class TestStancerSettings(PaymentsTestSuite):
	@classmethod
	def setUpClass(cls) -> None:
		super().setUpClass()
		doc = frappe.get_doc(
			{
				"doctype": "Stancer Settings",
				"gateway_name": "Stancer",
				"public_key": "ptest_xoSJDtq5YgZ2VPOe3ppcrnZS",
				"private_key": "stest_xoSJDtq5YgZ2VPOe3ppcrnZS",
				"card": 1,
				"sepa": 1,
			}
		)
		doc.insert(ignore_if_duplicate=True)
		if not frappe.db.exists("Payment Gateway", "Stancer-Stancer"):
			frappe.get_doc(
				{
					"doctype": "Payment Gateway",
					"gateway": "Stancer",
					"gateway_controller": "Stancer Settings",
					"gateway_settings": "Stancer",
				}
			).insert(ignore_if_duplicate=True)
		frappe.db.commit()

	def test_create_payment_intent(self):
		so = make_sales_order(
			company="_Test Company",
			warehouse="Stores - _TC",
			customer="_Test Customer",
			selling_price_list="_Test Price List",
			item_code=get_random("Item", filters={"disabled": 0, "has_variants": 0}),
			rate=5000,
			qty=1,
			do_not_submit=False,
		)

		payment_request = make_payment_request(so.doctype, so.name)
		payment_data = get_payment_data(payment_request)

		settings = frappe.get_doc("Stancer Settings", "Stancer")
		with (
			patch.object(StancerCustomersAPI, "create", return_value={"id": "x115644654651dcsdcs"}),
			patch.object(StancerPaymentIntentsAPI, "create", return_value=successful_payment_intent_object),
			patch(
				"payments.payment_gateways.doctype.stancer_settings.stancer_settings.get_url",
				side_effect=mock_https_get_url,
			),
		):
			url = settings.get_payment_url(**payment_data)
			self.assertEqual(url, "https://dokos.io?lang=fr")

			payment_request.reload()
			self.assertEqual(payment_request.transaction_reference, successful_payment_intent_object["id"])

	def test_payment_method_registration(self):
		so = make_sales_order(
			company="_Test Company",
			warehouse="Stores - _TC",
			customer="_Test Customer",
			selling_price_list="_Test Price List",
			item_code=get_random("Item", filters={"disabled": 0, "has_variants": 0}),
			rate=5000,
			qty=1,
			do_not_submit=False,
		)

		payment_request = make_payment_request(so.doctype, so.name)
		payment_data = get_payment_data(payment_request)

		settings = frappe.get_doc("Stancer Settings", "Stancer")

		with (
			patch.object(StancerCustomersAPI, "create", return_value={"id": mock_customer_id}),
			patch.object(StancerPaymentIntentsAPI, "create", return_value=successful_payment_intent_object),
			patch.object(
				StancerPaymentIntentsAPI, "get_payments", return_value=successful_payment_intent_object
			),
			patch(
				"payments.payment_gateways.doctype.stancer_settings.stancer_settings.get_url",
				side_effect=mock_https_get_url,
			),
		):
			# 1. Generate payment URL to create payment intent
			settings.get_payment_url(**payment_data)
			frappe.db.commit()

			# 2. Landing after payment has been registered
			self.assertRaises(
				frappe.exceptions.Redirect,
				settings.on_payment_success,
				"Payment Request",
				payment_request.name,
			)

			# 2. Card should be registered after landing
			customer = frappe.get_doc("Customer", so.customer)
			self.assertEqual(customer.payment_gateways_references[0].customer_id, mock_customer_id)
			self.assertEqual(customer.payment_gateways_references[0].payment_method, "card")
			self.assertEqual(customer.payment_gateways_references[0].payment_method_id, mock_card_id)

	def test_webhook_signature_verification(self):
		"""HMAC verification must accept a correctly-signed payload and reject tampered/expired ones.

		Regression test: compute() returns a single hex digest, but verify() did
		`_, computed = compute(...)`, which raised ValueError ("too many values to unpack") on every
		call — so signature verification always failed and the webhook endpoint 500'd.
		"""
		from datetime import datetime, timedelta, timezone

		from payments.payment_gateways.doctype.stancer_settings import compute, verify

		secret = "a3f1" * 16  # 64 hex chars, as Stancer secrets are
		raw = b'{"id":"evt_1","type":"payment.succeeded","data":{"object":{"id":"paym_1"}}}'
		now = datetime.now(tz=timezone.utc)
		signature = f"t={int(now.timestamp())},v1={compute(secret, raw, now)}"

		# A valid signature verifies without raising.
		verify(secret=secret, payload=raw, signature=signature, now=now)

		# A tampered body is rejected.
		with self.assertRaises(Exception):
			verify(secret=secret, payload=raw + b" ", signature=signature, now=now)

		# A signature older than the 1-minute tolerance is rejected.
		with self.assertRaises(Exception):
			verify(secret=secret, payload=raw, signature=signature, now=now + timedelta(minutes=2))

	def test_find_payment_request_for_reference(self):
		from payments.payment_gateways.doctype.stancer_settings.stancer_settings import (
			find_payment_request_for_reference,
		)

		payment_request = self._make_test_payment_request()
		frappe.db.set_value(
			"Payment Request", payment_request.name, "transaction_reference", "pi_lookup_test"
		)

		# Matches on the reference stored on the Payment Request.
		self.assertEqual(find_payment_request_for_reference("pi_lookup_test"), payment_request.name)
		# Falls back to the payment's order_id (Stancer sets it to the Payment Request name).
		self.assertEqual(
			find_payment_request_for_reference("paym_unknown", {"order_id": payment_request.name}),
			payment_request.name,
		)
		# No match returns None.
		self.assertIsNone(find_payment_request_for_reference("paym_nope", {"order_id": "PR-does-not-exist"}))

	def test_handle_webhooks_dispatches_to_payment_request(self):
		from payments.payment_gateways.doctype.stancer_settings.stancer_settings import (
			StancerSettings,
			handle_webhooks,
		)

		payment_request = self._make_test_payment_request()
		frappe.db.set_value("Payment Request", payment_request.name, "transaction_reference", "pi_wh_test")

		event = {
			"id": "evt_wh_1",
			"type": "payment.succeeded",
			"data": {"object": {"id": "paym_wh_1", "order_id": payment_request.name}},
		}
		integration_request = frappe.get_doc(
			{
				"doctype": "Integration Request",
				"request_description": "Webhook",
				"integration_request_service": "Stancer",
				"service_document": "payment",
				"service_status": "succeeded",
				"service_id": "pi_wh_test",
				"data": frappe.as_json(event),
				"payment_gateway_controller": "Stancer",
			}
		).insert(ignore_permissions=True)

		calls = []

		def fake_process_payment(self, doctype, docname):
			calls.append((doctype, docname))
			return "Paid"

		with patch.object(StancerSettings, "process_payment", fake_process_payment):
			handle_webhooks(doctype="Integration Request", docname=integration_request.name)

		# The webhook resolved the Payment Request from the stored reference and dispatched to it.
		self.assertEqual(calls, [("Payment Request", payment_request.name)])
		integration_request.reload()
		self.assertEqual(integration_request.status, "Completed")

	def test_get_or_create_payment_session_reuses_successful_session(self):
		payment_request = self._make_test_payment_request()
		payment_session = self._make_successful_payment_session(payment_request)

		settings = frappe.get_doc("Stancer Settings", "Stancer")

		# Processing an already successful payment again reuses its session...
		session = settings.get_or_create_payment_session(
			"Payment Request", payment_request.name, reference="paym_retry", reuse_successful_session=True
		)
		self.assertEqual(session.name, payment_session.name)

		# ...while a genuinely new session is still refused.
		with self.assertRaises(frappe.ValidationError):
			settings.get_or_create_payment_session(
				"Payment Request", payment_request.name, reference="pi_new"
			)

	def test_process_payment_retries_booking_of_successful_payment(self):
		"""A payment whose session is already successful but whose booking failed must be booked on retry.

		Regression test: update_payment_session tried to insert a new Payment Session, which was refused
		("already completed successfully") before on_payment_authorized could run, so the Payment Request
		stayed "Requested" forever.
		"""
		from payments.payment_gateways.doctype.stancer_settings.stancer_settings import StancerSettings

		payment_request = self._make_test_payment_request()
		self._make_successful_payment_session(payment_request)

		payment = {"id": "paym_retry", "status": "captured", "order_id": payment_request.name}
		settings = frappe.get_doc("Stancer Settings", "Stancer")
		with (
			patch.object(StancerSettings, "get_processed_payment", return_value=payment),
			patch.object(StancerPaymentsAPI, "get_list", return_value={"payments": [payment]}),
			patch.object(StancerSettings, "register_customer"),
			patch.object(
				type(payment_request), "on_payment_authorized", create=True
			) as on_payment_authorized,
		):
			status = settings.process_payment("Payment Request", payment_request.name)

		self.assertEqual(status, "Paid")
		on_payment_authorized.assert_called_once_with(status="Paid", reference_no="paym_retry")
		self.assertEqual(
			frappe.db.count(
				"Payment Session",
				{"reference_doctype": "Payment Request", "reference_name": payment_request.name},
			),
			1,
		)

	def test_process_payment_records_the_failure_reason(self):
		"""A refused payment writes Stancer's status and response code to the Payment Request."""
		from payments.payment_gateways.doctype.stancer_settings.stancer_settings import StancerSettings

		payment_request = self._make_test_payment_request()
		payment = {"id": "paym_refused", "status": "refused", "response": "51"}
		settings = frappe.get_doc("Stancer Settings", "Stancer")
		with (
			patch.object(StancerSettings, "get_processed_payment", return_value=payment),
			patch.object(StancerPaymentsAPI, "get_list", return_value={"payments": [payment]}),
			patch.object(StancerSettings, "register_customer"),
			patch.object(type(payment_request), "on_payment_authorized", create=True),
		):
			status = settings.process_payment("Payment Request", payment_request.name)

		self.assertEqual(status, "Failed")
		failed_reason = frappe.db.get_value("Payment Request", payment_request.name, "failed_reason")
		self.assertIn("refused", failed_reason)
		self.assertIn("51", failed_reason)

	def _make_successful_payment_session(self, payment_request):
		return frappe.get_doc(
			{
				"doctype": "Payment Session",
				"payment_gateway": "Stancer-Stancer",
				"reference_doctype": "Payment Request",
				"reference_name": payment_request.name,
				"payment_gateway_reference": "paym_retry",
				"status": "Success",
			}
		).insert(ignore_permissions=True)

	def _make_test_payment_request(self):
		so = make_sales_order(
			company="_Test Company",
			warehouse="Stores - _TC",
			customer="_Test Customer",
			selling_price_list="_Test Price List",
			item_code=get_random("Item", filters={"disabled": 0, "has_variants": 0}),
			rate=5000,
			qty=1,
			do_not_submit=False,
		)
		return make_payment_request(so.doctype, so.name)


def mock_https_get_url(*args, **kwargs):
	"""Stancer requires HTTPS return URLs; production sites serve over HTTPS but
	the test site is served over HTTP, so simulate a secure site here."""
	from frappe.utils import get_url

	return get_url(*args, **kwargs).replace("http://", "https://", 1)


def make_payment_request(reference_doctype=None, reference_name=None):
	ref = frappe.get_doc(reference_doctype, reference_name)
	payment_request = frappe.get_doc(
		{
			"doctype": "Payment Request",
			"company": ref.company,
			"grand_total": ref.grand_total,
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"payment_gateway": "Stancer-Stancer",
		}
	).insert(ignore_mandatory=True)

	return payment_request


def get_payment_data(payment_request):
	return {
		"amount": payment_request.grand_total,
		"title": "Tes Payment",
		"description": "Test Payment",
		"reference_doctype": "Payment Request",
		"reference_docname": payment_request.name,
		"payer_email": "hello@dokos.io",
		"payer_name": "Test User",
		"order_id": payment_request.name,
		"currency": "EUR",
		"payment_key": payment_request.payment_key,
	}


mock_customer_id = "cust_yWYfCSzsUUhr9KwMv7vuLZHX"
mock_card_id = "card_yWYfCSzsUUhr9KwMv7vuLZHX"

successful_payment_intent_object = {
	"id": "pi_yWYfCSzsUUhr9KwMv7vuLZHX",
	"customer": mock_customer_id,
	"payment": "paym_yWYfCSzsUUhr9KwMv7vuLZHX",
	"methods_allowed": ["card"],
	"order_id": "string",
	"card": "card_yWYfCSzsUUhr9KwMv7vuLZHX",
	"sepa": "sepa_yWYfCSzsUUhr9KwMv7vuLZHX",
	"amount": 10000,
	"currency": "str",
	"description": "string",
	"status": "require_payment_method",
	"metadata": None,
	"url": "https://dokos.io",
	"threeds": "required",
	"return_url": "https://dokos.io",
	"capture": True,
	"payments": [
		{
			"id": "paym_yWYfCSzsUUhr9KwMv7vuLZHX",
			"amount": 50,
			"auth": {},
			"capture": True,
			"created": "1512518400",
			"currency": "eur",
			"customer": {
				"id": mock_customer_id,
				"country": "FR",
				"created": "UniqueId123",
				"date_birth": "1950-05-04",
				"email": "test@test.com",
				"external_id": "UniqueId123",
				"legal_id": "AA732A82C93V20",
				"mobile": "+33100000000",
				"name": "Arthur Martin",
				"deleted": True,
			},
			"date_settlement": "2021-09-10",
			"date_bank": "2021-09-11",
			"description": "A simple description",
			"device": {},
			"fee": 2,
			"method": "card",
			"methods_allowed": [],
			"order_id": "NonUniqueId123",
			"unique_id": "UniqueId123",
			"response": "00",
			"response_author": "string",
			"return_url": "https://dokos.io",
			"card": {
				"customer": [
					mock_customer_id,
					"cust_SEqIZS1c23dfKculquz8idzR",
					"cust_Mu73X3xO3IEjjj8MlPsSGLbV",
					"cust_tY9xDPqoN4xxAuSkgElNacab",
					"cust_5O6cpeO4Ofy1QqY2NfdzheAD",
				],
				"brand": "visa",
				"country": "FR",
				"created": "1512518400",
				"exp_month": 12,
				"exp_year": 2029,
				"external_id": "UniqueId123",
				"funding": "credit",
				"id": mock_card_id,
				"last4": "4242",
				"name": "My card",
				"nature": "personal",
				"network": "visa",
				"zip_code": "75001",
				"deleted": True,
			},
			"sepa": {},
			"status": "refused",
		}
	],
}


class TestStancerWebhookRegistration(PaymentsTestSuite):
	"""Stancer webhooks are created through POST /v2/webhooks/ and point at the v2 ingress."""

	def setUp(self):
		self.settings = frappe.get_doc(
			{
				"doctype": "Stancer Settings",
				"gateway_name": "Stancer Webhooks",
				"public_key": "ptest_xoSJDtq5YgZ2VPOe3ppcrnZS",
				"private_key": "stest_xoSJDtq5YgZ2VPOe3ppcrnZS",
				"card": 1,
			}
		).insert(ignore_if_duplicate=True)

	def test_webhook_url_targets_the_v2_ingress(self):
		from payments.payment_gateways.doctype.stancer_settings.stancer_settings import get_webhook_url

		url = get_webhook_url(self.settings)
		self.assertIn("/api/method/payments.webhooks.handle?gateway=Stancer-Stancer+Webhooks", url)

	def test_create_stores_the_signing_secret(self):
		from payments.payment_gateways.doctype.stancer_settings.api import StancerWebhooksAPI
		from payments.payment_gateways.doctype.stancer_settings.stancer_settings import (
			create_webhooks,
			get_webhook_url,
		)

		url = get_webhook_url(self.settings)
		created = {"id": "we_" + "a" * 24, "url": url, "enabled": True, "secret": "ab" * 32}
		with (
			patch.object(StancerWebhooksAPI, "list_all", return_value=[]),
			patch.object(StancerWebhooksAPI, "create", return_value=created) as create,
		):
			result = create_webhooks(self.settings)

		create.assert_called_once_with(data={"url": url, "enabled": True})
		self.assertEqual(result, {"url": url, "enabled": True})
		self.settings.reload()
		self.assertEqual(self.settings.get_password("webhook_secret_key"), "ab" * 32)

	def test_existing_endpoint_is_reused(self):
		from payments.payment_gateways.doctype.stancer_settings.api import StancerWebhooksAPI
		from payments.payment_gateways.doctype.stancer_settings.stancer_settings import (
			create_webhooks,
			get_webhook_url,
		)

		url = get_webhook_url(self.settings)
		existing = {"id": "we_" + "b" * 24, "url": url, "enabled": True, "secret": "cd" * 32}
		with (
			patch.object(StancerWebhooksAPI, "list_all", return_value=[existing]),
			patch.object(StancerWebhooksAPI, "create") as create,
		):
			create_webhooks(self.settings)

		create.assert_not_called()

	def test_list_does_not_expose_secrets(self):
		from payments.payment_gateways.doctype.stancer_settings.api import StancerWebhooksAPI
		from payments.payment_gateways.doctype.stancer_settings.stancer_settings import get_webhooks

		endpoint = {"id": "we_" + "c" * 24, "url": "https://example.org/x", "enabled": True, "secret": "ef"}
		with patch.object(StancerWebhooksAPI, "list_all", return_value=[endpoint]):
			result = get_webhooks(self.settings.name)

		self.assertNotIn("secret", result["webhook_endpoints"][0])

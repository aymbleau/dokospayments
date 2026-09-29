# Copyright (c) 2024, Frappe Technologies and Contributors
# For license information, please see license.txt

from unittest.mock import patch

import frappe
from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
from frappe.utils.make_random import get_random

from payments.payment_gateways.doctype.helloasso_settings.helloasso_settings import (
	HelloAssoSettings,
	handle_webhooks,
)
from payments.tests.utils import PaymentsTestSuite

TEST_HELLOASSO = "_Test HelloAsso"


class TestHelloAssoSettings(PaymentsTestSuite):
	@classmethod
	def setUpClass(cls) -> None:
		super().setUpClass()
		if not frappe.db.exists("HelloAsso Settings", TEST_HELLOASSO):
			# on_update reaches out to the HelloAsso API (token + organization slug); skip it so the
			# fixture can be created offline.
			with patch.object(HelloAssoSettings, "on_update", lambda self: None):
				frappe.get_doc(
					{
						"doctype": "HelloAsso Settings",
						"gateway_name": TEST_HELLOASSO,
						"organization_slug": "test-org",
					}
				).insert(ignore_if_duplicate=True, ignore_mandatory=True)
		frappe.db.commit()

	def _make_payment_request(self):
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
		return frappe.get_doc(
			{
				"doctype": "Payment Request",
				"grand_total": so.grand_total,
				"reference_doctype": so.doctype,
				"reference_name": so.name,
			}
		).insert(ignore_mandatory=True)

	def test_handle_webhooks_dispatches_to_payment_request(self):
		payment_request = self._make_payment_request()

		# HelloAsso echoes back the metadata we attached to the checkout intent.
		event = {
			"eventType": "Payment",
			"data": {"state": "Authorized"},
			"metadata": {
				"reference_doctype": "Payment Request",
				"reference_docname": payment_request.name,
			},
		}
		integration_request = frappe.get_doc(
			{
				"doctype": "Integration Request",
				"request_description": "Webhook",
				"integration_request_service": "HelloAsso",
				"service_document": "Payment",
				"service_status": "Authorized",
				"data": frappe.as_json(event),
				"payment_gateway_controller": TEST_HELLOASSO,
			}
		).insert(ignore_permissions=True)

		calls = []

		def fake_process_payment(self, doctype, docname):
			calls.append((doctype, docname))
			return "Paid"

		with patch.object(HelloAssoSettings, "process_payment", fake_process_payment):
			handle_webhooks(doctype="Integration Request", docname=integration_request.name)

		self.assertEqual(calls, [("Payment Request", payment_request.name)])
		integration_request.reload()
		self.assertEqual(integration_request.status, "Completed")

	def test_handle_webhooks_refuses_to_act_once_the_gateway_is_on_v2(self):
		"""The legacy endpoint must not drive a v2 gateway.

		HelloAsso is registered in ``payment_v2_controllers``, so its events belong to the Payment
		Session Log's state machine. A callback URL still pointing at this old endpoint has to be
		acknowledged (200, so HelloAsso stops retrying) but must NOT settle the payment a second time.
		"""
		gateway = "HelloAsso-" + TEST_HELLOASSO
		if not frappe.db.exists("Payment Gateway", gateway):
			frappe.get_doc(
				{
					"doctype": "Payment Gateway",
					"gateway": gateway,
					"gateway_settings": "HelloAsso Settings",
					"gateway_controller": TEST_HELLOASSO,
				}
			).insert(ignore_permissions=True)

		payment_request = self._make_payment_request()
		event = {
			"eventType": "Payment",
			"data": {"state": "Authorized"},
			"metadata": {
				"reference_doctype": "Payment Request",
				"reference_docname": payment_request.name,
			},
		}
		integration_request = frappe.get_doc(
			{
				"doctype": "Integration Request",
				"request_description": "Webhook",
				"integration_request_service": "HelloAsso",
				"service_document": "Payment",
				"data": frappe.as_json(event),
				"payment_gateway_controller": TEST_HELLOASSO,
			}
		).insert(ignore_permissions=True)

		with patch.object(
			HelloAssoSettings, "process_payment", lambda self, dt, dn: self.fail("v1 must not dispatch")
		):
			handle_webhooks(doctype="Integration Request", docname=integration_request.name)

		integration_request.reload()
		self.assertEqual(integration_request.status, "Not Handled")

	def _make_helloasso_payment_request(self):
		gateway = "HelloAsso-" + TEST_HELLOASSO
		if not frappe.db.exists("Payment Gateway", gateway):
			frappe.get_doc(
				{
					"doctype": "Payment Gateway",
					"gateway": gateway,
					"gateway_settings": "HelloAsso Settings",
					"gateway_controller": TEST_HELLOASSO,
				}
			).insert(ignore_permissions=True)

		payment_request = self._make_payment_request()
		payment_request.db_set({"payment_gateway": gateway, "transaction_reference": "checkout-intent-1"})
		return payment_request

	def _process_authorized_payment(self, payment_request, calls):
		# HelloAsso's JSON carries the payment id as an integer.
		payment = {"id": 94928338, "state": "Authorized"}

		def fake_on_payment_authorized(pr, status=None, reference_no=None):
			calls.append((status, reference_no))

		# process_payment commits; keep the fixtures inside the test's rollback, or the gateway
		# created here would make the other tests see HelloAsso as a v2 gateway.
		with (
			patch.object(frappe.db, "commit"),
			patch.object(HelloAssoSettings, "get_processed_payment", return_value=payment),
			patch(
				"erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest.on_payment_authorized",
				fake_on_payment_authorized,
			),
		):
			return frappe.get_doc("HelloAsso Settings", TEST_HELLOASSO).process_payment(
				"Payment Request", payment_request.name
			)

	def test_process_payment_passes_payment_id_as_string(self):
		"""An integer HelloAsso id must reach set_as_paid as a str, which it is type-checked for."""
		payment_request = self._make_helloasso_payment_request()
		calls = []

		self.assertEqual(self._process_authorized_payment(payment_request, calls), "Paid")
		self.assertEqual(calls, [("Paid", "94928338")])

	def test_process_payment_is_retryable_after_session_success(self):
		"""A second pass (webhook after the return page) must reuse the successful session.

		Opening a new one is refused with "already completed", which left the Payment Request
		Pending for good whenever the first pass failed after marking the session Success.
		"""
		payment_request = self._make_helloasso_payment_request()
		calls = []

		self._process_authorized_payment(payment_request, calls)
		self._process_authorized_payment(payment_request, calls)

		self.assertEqual(calls, [("Paid", "94928338")] * 2)
		sessions = frappe.get_all(
			"Payment Session",
			filters={"reference_doctype": "Payment Request", "reference_name": payment_request.name},
			fields=["status", "payment_gateway_reference"],
		)
		self.assertEqual(
			[(s.status, s.payment_gateway_reference) for s in sessions], [("Success", "94928338")]
		)

	def test_handle_webhooks_ignores_events_without_payment_request(self):
		event = {"eventType": "Organization", "data": {}, "metadata": {}}
		integration_request = frappe.get_doc(
			{
				"doctype": "Integration Request",
				"request_description": "Webhook",
				"integration_request_service": "HelloAsso",
				"service_document": "Organization",
				"data": frappe.as_json(event),
				"payment_gateway_controller": TEST_HELLOASSO,
			}
		).insert(ignore_permissions=True)

		# Must not raise, and must not dispatch: unrelated events are acknowledged as Not Handled.
		with patch.object(
			HelloAssoSettings, "process_payment", lambda self, dt, dn: self.fail("should not dispatch")
		):
			handle_webhooks(doctype="Integration Request", docname=integration_request.name)

		integration_request.reload()
		self.assertEqual(integration_request.status, "Not Handled")

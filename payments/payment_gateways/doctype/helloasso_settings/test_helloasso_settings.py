# Copyright (c) 2024, Frappe Technologies and Contributors
# For license information, please see license.txt

from unittest.mock import patch

import frappe
from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
from frappe.utils.make_random import get_random

from payments.patches.v2_0 import retry_stuck_helloasso_payments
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
		# Test fixture must be visible to the webhook handler's own transaction.
		frappe.db.commit()  # nosemgrep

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
				"company": so.company,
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

	def _make_helloasso_payment_request(self, status="Requested", session_status=None):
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
		payment_request.db_set(
			{
				"docstatus": 1,
				"status": status,
				"payment_gateway": gateway,
				"transaction_reference": "checkout-intent-1",
			}
		)
		if session_status:
			frappe.get_doc(
				{
					"doctype": "Payment Session",
					"payment_gateway": gateway,
					"reference_doctype": "Payment Request",
					"reference_name": payment_request.name,
					"payment_gateway_reference": "94928338",
				}
			).insert(ignore_permissions=True).db_set("status", session_status)

		return payment_request

	def test_process_payment_passes_payment_id_as_string(self):
		"""HelloAsso ids are integers; set_as_paid is type-checked for str."""
		payment_request = self._make_helloasso_payment_request()
		calls = []

		def fake_on_payment_authorized(pr, status=None, reference_no=None):
			calls.append((status, reference_no))

		# process_payment commits; keep the fixtures inside the test's rollback.
		with (
			patch.object(frappe.db, "commit"),
			patch.object(
				HelloAssoSettings,
				"get_processed_payment",
				return_value={"id": 94928338, "state": "Authorized"},
			),
			patch(
				"erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest.on_payment_authorized",
				fake_on_payment_authorized,
			),
		):
			status = frappe.get_doc("HelloAsso Settings", TEST_HELLOASSO).process_payment(
				"Payment Request", payment_request.name
			)

		self.assertEqual(status, "Paid")
		self.assertEqual(calls, [("Paid", "94928338")])

	def test_patch_retries_only_collected_but_unbooked_payments(self):
		stuck = self._make_helloasso_payment_request(session_status="Success")
		not_collected = self._make_helloasso_payment_request(session_status="Pending")
		already_paid = self._make_helloasso_payment_request(status="Paid", session_status="Success")

		enqueued = []
		with patch.object(
			frappe, "enqueue", lambda *args, **kwargs: enqueued.append(kwargs["payment_request"])
		):
			retry_stuck_helloasso_payments.execute()

		self.assertIn(stuck.name, enqueued)
		self.assertNotIn(not_collected.name, enqueued)
		self.assertNotIn(already_paid.name, enqueued)

	def test_patch_retry_processes_the_payment_with_its_gateway_settings(self):
		stuck = self._make_helloasso_payment_request(session_status="Success")

		calls = []

		def fake_process_payment(settings, doctype, docname):
			calls.append((settings.name, doctype, docname))
			return "Paid"

		with patch.object(HelloAssoSettings, "process_payment", fake_process_payment):
			retry_stuck_helloasso_payments.retry_payment_request(stuck.name)

		self.assertEqual(calls, [(TEST_HELLOASSO, "Payment Request", stuck.name)])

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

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

# Copyright (c) 2024, Frappe Technologies and Contributors
# For license information, please see license.txt

import frappe
from unittest.mock import patch
from frappe.tests.utils import FrappeTestCase
from frappe.utils.make_random import get_random

from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
from payments.payment_gateways.doctype.stancer_settings.api import (
	StancerCustomersAPI,
	StancerPaymentIntentsAPI,
)

test_dependencies = ["Item", "Price List"]

class TestStancerSettings(FrappeTestCase):
	@classmethod
	def setUpClass(cls) -> None:

		frappe.get_doc(
			{
				"doctype": "Stancer Settings",
				"gateway_name": "Stancer",
				"public_key": "ptest_xoSJDtq5YgZ2VPOe3ppcrnZS",
				"private_key": "stest_xoSJDtq5YgZ2VPOe3ppcrnZS",
				"card": 1,
				"sepa": 1,
			}
		).insert(ignore_if_duplicate=True)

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
		payment_data = {
			"amount": 100.0,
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

		settings = frappe.get_doc("Stancer Settings", "Stancer")
		with (
			patch.object(
				StancerCustomersAPI, "create", return_value={"id": "x115644654651dcsdcs"}
			),
			patch.object(StancerPaymentIntentsAPI, "create", return_value=payment_intent_object),
		):
			url = settings.get_payment_url(**payment_data)
			self.assertEqual(url, "https://dokos.io?lang=fr")


def make_payment_request(reference_doctype=None, reference_name=None):
	payment_request = frappe.get_doc(
		{
			"doctype": "Payment Request",
			"grand_total": 100.0,
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"payment_gateway": "Stancer-Stancer",
		}
	).insert(ignore_mandatory=True)

	return payment_request


payment_intent_object = {
	"id": "pi_yWYfCSzsUUhr9KwMv7vuLZHX",
	"customer": "cust_yWYfCSzsUUhr9KwMv7vuLZHX",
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
}

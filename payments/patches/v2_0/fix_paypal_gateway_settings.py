# Copyright (c) 2026, Dokos SAS and contributors
# For license information, please see license.txt

"""Backfill ``gateway_settings`` on the PayPal ``Payment Gateway`` row.

``PayPalSettings.validate`` used to call ``create_payment_gateway("PayPal")`` without a ``settings``
argument, so the row was created with a NULL ``gateway_settings``. That field is what
``is_v2_gateway`` looks up in the ``payment_v2_controllers`` hook — so PayPal could never resolve its
v2 controller and stayed on the v1 flow no matter what the hook said.

The call site is fixed, but ``create_payment_gateway`` only ever *creates*: it leaves an existing row
alone. Sites that already have the PayPal gateway therefore need the value put right here.
"""

import frappe


def execute():
	if not frappe.db.exists("Payment Gateway", "PayPal"):
		return
	if frappe.db.get_value("Payment Gateway", "PayPal", "gateway_settings"):
		return
	frappe.db.set_value("Payment Gateway", "PayPal", "gateway_settings", "PayPal Settings")

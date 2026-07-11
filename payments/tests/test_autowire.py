# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

"""payments installs on bare Frappe and wires itself into ERPNext when ERPNext shows up.

`make_custom_fields` skips custom fields whose target doctype does not exist, so installing payments
before ERPNext leaves the ERPNext-facing fields uncreated. `after_app_install` is what completes the
wiring — without it those fields stay missing until someone runs `bench migrate`, and the v2 Payment
Entry silently books to the bank account instead of the clearing account.
"""

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from payments.utils.utils import after_app_install, get_custom_fields


class TestAutoWire(FrappeTestCase):
	def test_erpnext_fields_are_declared(self):
		fields = get_custom_fields()
		self.assertIn("Payment Request", fields)
		self.assertIn("Mode of Payment Account", fields)

		mop = [f["fieldname"] for f in fields["Mode of Payment Account"]]
		self.assertIn("clearing_account", mop)
		self.assertIn("fee_tax_rate", mop)

	def test_after_app_install_wires_the_fields(self):
		"""Installing ERPNext after payments must create the fields payments skipped at its own install."""
		with patch("payments.utils.utils.make_custom_fields") as make:
			after_app_install("erpnext")
		make.assert_called_once()

	def test_after_app_install_skips_payments_itself(self):
		"""after_install already did the work; doing it twice would be pointless noise."""
		with patch("payments.utils.utils.make_custom_fields") as make:
			after_app_install("payments")
		make.assert_not_called()

	def test_fields_actually_exist_on_this_site(self):
		"""End state: on a site with both apps, the ERPNext-facing fields are present."""
		for doctype, fieldname in (
			("Payment Request", "payment_session_log"),
			("Mode of Payment Account", "clearing_account"),
			("Mode of Payment Account", "fee_tax_rate"),
		):
			self.assertTrue(
				frappe.get_meta(doctype).has_field(fieldname),
				f"{doctype}.{fieldname} is missing — payments did not wire itself into ERPNext",
			)

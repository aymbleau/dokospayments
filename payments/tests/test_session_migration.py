# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

import frappe
from frappe.tests.utils import FrappeTestCase

from payments.patches.v2_0.migrate_payment_sessions_to_psl import execute


class TestSessionMigration(FrappeTestCase):
	def setUp(self):
		frappe.db.delete("Payment Session Log Line")
		frappe.db.delete("Payment Session Log")
		frappe.db.delete("Payment Session")

	def _session(self, status, ref_dt, ref_dn, pgref):
		return frappe.get_doc(
			{
				"doctype": "Payment Session",
				"status": status,
				"payment_gateway_reference": pgref,
				"reference_doctype": ref_dt,
				"reference_name": ref_dn,
				"data": "{}",
			}
		).insert(ignore_permissions=True)

	def test_migration_maps_statuses(self):
		gateways = frappe.get_all("Payment Gateway", limit=2, pluck="name")
		self._session("Pending", "User", "Administrator", "cs_p")
		self._session("Success", "User", "Guest", "cs_s")
		self._session("Failed", "Payment Gateway", gateways[0], "cs_f")
		self._session("Closed", "Payment Gateway", gateways[1], "cs_c")

		execute()

		def log(pgref):
			return frappe.get_doc("Payment Session Log", {"gateway_reference": pgref})

		self.assertEqual(log("cs_p").status, "Started")
		self.assertEqual(log("cs_p").terminal, 0)
		self.assertEqual(log("cs_s").status, "Paid")
		self.assertEqual(log("cs_s").terminal, 1)
		self.assertEqual(log("cs_f").status, "Failed")
		self.assertEqual(log("cs_f").terminal, 1)
		self.assertEqual(log("cs_c").status, "Abandoned")
		# The reference is preserved.
		self.assertEqual(log("cs_s").reference_docname, "Guest")

	def test_migration_is_idempotent(self):
		self._session("Success", "User", "Administrator", "cs_idem")
		execute()
		execute()
		self.assertEqual(frappe.db.count("Payment Session Log", {"gateway_reference": "cs_idem"}), 1)

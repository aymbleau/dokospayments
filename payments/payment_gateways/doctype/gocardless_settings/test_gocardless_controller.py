# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

import frappe
from frappe.tests.utils import FrappeTestCase

from payments.payment_gateways.doctype.gocardless_settings.gocardless_controller import (
	GoCardlessController,
)
from payments.types import SessionStates


class TestGoCardlessController(FrappeTestCase):
	def test_map_remote_state(self):
		c = GoCardlessController("x", settings=None)
		self.assertEqual(c._map_remote_state({"action": "confirmed"}), SessionStates.PAID)
		self.assertEqual(c._map_remote_state({"action": "paid_out"}), SessionStates.PAID)
		self.assertEqual(c._map_remote_state({"action": "failed"}), SessionStates.FAILED)
		self.assertEqual(c._map_remote_state({"action": "charged_back"}), SessionStates.FAILED)
		self.assertEqual(c._map_remote_state({"action": "submitted"}), SessionStates.PROCESSING)

	def test_find_session_log_by_payment_link(self):
		psl = frappe.new_doc("Payment Session Log")
		psl.gateway_reference = "PM123"
		psl.insert(ignore_permissions=True)
		c = GoCardlessController("x", settings=None)
		self.assertEqual(c.find_session_log({"links": {"payment": "PM123"}}), psl.name)
		self.assertIsNone(c.find_session_log({"links": {"payment": "PM_unknown"}}))

	def test_not_registered_as_v2(self):
		# GoCardless intentionally stays on v1 until its mandate flow is wired.
		mapping = frappe.get_hooks("payment_v2_controllers") or {}
		self.assertNotIn("GoCardless Settings", mapping)

	def test_initiate_not_implemented(self):
		c = GoCardlessController("x", settings=None)
		with self.assertRaises(NotImplementedError):
			c._initiate(None, None)

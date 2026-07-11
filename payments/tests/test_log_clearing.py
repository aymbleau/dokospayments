# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

"""Log clearing must never destroy the evidence the v2 design exists to preserve.

`Payment Session Log` is the authoritative record of an attempt. Clearing it by age alone — the way
an ordinary log is cleared — would delete unresolved attempts (objective 2), escalated ones, and
sessions a refund or chargeback may still land against months later.
"""

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, now_datetime

from payments.payments.doctype.payment_session_log.payment_session_log import PaymentSessionLog
from payments.payments.doctype.payment_webhook_log.payment_webhook_log import PaymentWebhookLog

GATEWAY = "_Test Clearing Gateway"


class TestLogClearing(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not frappe.db.exists("Payment Gateway", GATEWAY):
			frappe.get_doc(
				{"doctype": "Payment Gateway", "gateway": GATEWAY, "gateway_settings": "Stripe Settings"}
			).insert(ignore_permissions=True)

	def setUp(self):
		frappe.db.delete("Payment Session Log Line")
		frappe.db.delete("Payment Session Log")
		frappe.db.delete("Payment Webhook Log")

	def _aged_psl(self, status, days=400, **kwargs):
		psl = frappe.new_doc("Payment Session Log")
		psl.payment_gateway = GATEWAY
		psl.amount = 10
		psl.status = status
		psl.terminal = 1
		for k, v in kwargs.items():
			setattr(psl, k, v)
		psl.insert(ignore_permissions=True)
		# Age the row past the clearing window without going through the state machine.
		old = add_days(now_datetime(), -days)
		frappe.db.set_value("Payment Session Log", psl.name, "modified", old, update_modified=False)
		return psl.name

	def test_disposable_terminals_are_cleared(self):
		names = [self._aged_psl(s) for s in ("Abandoned", "Failed", "Error")]
		PaymentSessionLog.clear_old_logs(days=180)
		for name in names:
			self.assertFalse(frappe.db.exists("Payment Session Log", name), f"{name} should be cleared")

	def test_paid_sessions_are_never_cleared(self):
		"""A chargeback or dispute can land 120+ days after payment, and a refund needs its session."""
		name = self._aged_psl("Paid")
		PaymentSessionLog.clear_old_logs(days=180)
		self.assertTrue(frappe.db.exists("Payment Session Log", name))

	def test_unresolved_sessions_are_never_cleared(self):
		"""Objective 2: an attempt whose outcome is unknown is precisely what must not be lost."""
		name = self._aged_psl("Processing", terminal=0)
		PaymentSessionLog.clear_old_logs(days=180)
		self.assertTrue(frappe.db.exists("Payment Session Log", name))

	def test_escalated_sessions_are_never_cleared(self):
		name = self._aged_psl("Error", escalated=1)
		PaymentSessionLog.clear_old_logs(days=180)
		self.assertTrue(frappe.db.exists("Payment Session Log", name))

	def test_sessions_carrying_a_payment_entry_are_never_cleared(self):
		name = self._aged_psl("Failed")
		# Set the link directly: the point is the clearing filter, not Payment Entry creation.
		frappe.db.set_value(
			"Payment Session Log", name, "payment_entry", "PE-TEST-CLEARING", update_modified=False
		)
		PaymentSessionLog.clear_old_logs(days=180)
		self.assertTrue(frappe.db.exists("Payment Session Log", name))

	def test_recent_sessions_are_not_cleared(self):
		name = self._aged_psl("Failed", days=5)
		PaymentSessionLog.clear_old_logs(days=180)
		self.assertTrue(frappe.db.exists("Payment Session Log", name))

	def _aged_webhook(self, status, days=400):
		log = frappe.get_doc(
			{"doctype": "Payment Webhook Log", "gateway": GATEWAY, "status": status}
		).insert(ignore_permissions=True)
		old = add_days(now_datetime(), -days)
		frappe.db.set_value("Payment Webhook Log", log.name, "modified", old, update_modified=False)
		return log.name

	def test_handled_webhooks_are_cleared_but_evidence_is_kept(self):
		processed = self._aged_webhook("Processed")
		duplicate = self._aged_webhook("Duplicate")
		rejected = self._aged_webhook("Rejected")
		failed = self._aged_webhook("Failed")

		PaymentWebhookLog.clear_old_logs(days=90)

		self.assertFalse(frappe.db.exists("Payment Webhook Log", processed))
		self.assertFalse(frappe.db.exists("Payment Webhook Log", duplicate))
		# A rejected signature or a failed mapping is evidence, and "replay" needs the raw body.
		self.assertTrue(frappe.db.exists("Payment Webhook Log", rejected))
		self.assertTrue(frappe.db.exists("Payment Webhook Log", failed))

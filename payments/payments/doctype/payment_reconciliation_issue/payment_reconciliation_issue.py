# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document

# Issues an accountant has to act on, as opposed to those an integrator diagnoses.
ACCOUNTING_ISSUE_TYPES = ("Chargeback", "Duplicate Payment", "Unbooked Payment", "Payout Discrepancy")


class PaymentReconciliationIssue(Document):
	def after_insert(self):
		if self.issue_type in ACCOUNTING_ISSUE_TYPES:
			self.notify_accountants()

	def notify_accountants(self):
		"""Tell the accountants: nothing else in the books changes when a gateway takes money back."""
		from frappe.desk.doctype.notification_log.notification_log import enqueue_create_notification
		from frappe.utils.user import get_users_with_role

		users = [user for user in get_users_with_role("Accounts Manager") if user != "Administrator"]
		if not users:
			return

		enqueue_create_notification(
			users,
			{
				"type": "Alert",
				"document_type": self.doctype,
				"document_name": self.name,
				"subject": frappe._("{0} on {1}: {2}").format(
					frappe._(self.issue_type),
					self.payment_gateway or frappe._("a payment gateway"),
					self.details,
				),
				"from_user": frappe.session.user,
			},
		)

	@staticmethod
	def open_unique(gateway_reference: str, issue_type: str, details: str, **fields) -> str | None:
		"""Open an issue for a gateway object exactly once, whatever happened to it since.

		``open_once`` only looks at open issues, which suits a failure that may come back. A rejected
		debit or a duplicate payment does not come back: once an accountant has resolved it, the next
		payout sweep reading the same gateway object must not raise it again.
		"""
		if frappe.db.exists(
			"Payment Reconciliation Issue", {"gateway_reference": gateway_reference, "issue_type": issue_type}
		):
			return None

		return (
			frappe.get_doc(
				{
					"doctype": "Payment Reconciliation Issue",
					"issue_type": issue_type,
					"status": "Open",
					"gateway_reference": gateway_reference,
					"details": details,
					**fields,
				}
			)
			.insert(ignore_permissions=True)
			.name
		)

	@staticmethod
	def open_once(dedupe_filters: dict, details: str, **fields) -> None:
		"""Open an issue for this situation, or refresh the one already open for it.

		Refreshing matters for the settlement sweep: a file that fails again for a different reason
		must not keep showing the first traceback while the DDH Inbound File shows the second. The
		whole row is refreshed, not just the text — a stale ``error_log`` pointing at the *previous*
		failure is worse than none, because it reads as the explanation for what is on screen.
		"""
		existing = frappe.db.exists("Payment Reconciliation Issue", {**dedupe_filters, "status": "Open"})
		if existing:
			frappe.db.set_value("Payment Reconciliation Issue", existing, {**fields, "details": details})
			return

		frappe.get_doc(
			{
				"doctype": "Payment Reconciliation Issue",
				"issue_type": "Other",
				"status": "Open",
				"details": details,
				**dedupe_filters,
				**fields,
			}
		).insert(ignore_permissions=True)

	@classmethod
	def open_for_session(cls, psl, details: str, issue_type: str = "Other", **fields) -> None:
		"""``open_once`` keyed on a Payment Session Log, carrying what an operator needs to act.

		One open issue per session *per cause*: a payment that fails to settle usually fails again on
		the next delivery of the same event, and three identical rows help nobody — but a chargeback
		landing on a session that already failed to book is a second, unrelated problem, and folding
		it into the first row would overwrite the diagnostics for both.
		"""
		cls.open_once(
			{"payment_session_log": psl.name, "issue_type": issue_type},
			details,
			payment_gateway=psl.payment_gateway,
			reference_doctype=psl.reference_doctype,
			reference_docname=psl.reference_docname,
			amount=psl.amount,
			currency=psl.currency,
			**fields,
		)

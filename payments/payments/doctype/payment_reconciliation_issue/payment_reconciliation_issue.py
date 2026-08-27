# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document


class PaymentReconciliationIssue(Document):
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

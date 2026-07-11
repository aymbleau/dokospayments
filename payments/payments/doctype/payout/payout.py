# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document
from frappe.utils import flt


class Payout(Document):
	def validate(self):
		self.compute_totals()

	def compute_totals(self):
		self.gross_amount = sum(flt(i.gross_amount) for i in self.items)
		self.total_fees = sum(flt(i.fee_amount) for i in self.items)
		self.net_amount = sum(flt(i.net_amount) for i in self.items)

	def on_submit(self):
		from payments.payouts import book_payout_journal_entry

		journal_entry = book_payout_journal_entry(self)
		self.db_set("journal_entry", journal_entry.name if journal_entry else None)
		self.db_set("status", "Booked")

		# Link each settled attempt back to this payout for traceability.
		for item in self.items:
			if item.payment_session_log:
				frappe.db.set_value("Payment Session Log", item.payment_session_log, "payout", self.name)

	def on_cancel(self):
		self.flags.ignore_links = True
		if self.journal_entry:
			je = frappe.get_doc("Journal Entry", self.journal_entry)
			if je.docstatus == 1:
				je.cancel()
		for item in self.items:
			if item.payment_session_log:
				frappe.db.set_value("Payment Session Log", item.payment_session_log, "payout", None)
		self.db_set("status", "Draft")

# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document


class PaymentWebhookLog(Document):
	@staticmethod
	def clear_old_logs(days: int = 90) -> None:
		"""Purge processed webhook payloads, keeping anything still actionable.

		Raw bodies are bulky and, once processed, of no further use. But a webhook that was rejected
		or failed is evidence — of a signature problem, a gateway misconfiguration, or an event we
		could not map to a session — and the "replay" action needs the body it would replay. So only
		fully-handled events (``Processed`` / ``Duplicate``) age out.
		"""
		from frappe.query_builder import Interval
		from frappe.query_builder.functions import Now

		table = frappe.qb.DocType("Payment Webhook Log")
		frappe.db.delete(
			table,
			filters=(
				(table.modified < (Now() - Interval(days=days)))
				& (table.status.isin(("Processed", "Duplicate")))
			),
		)

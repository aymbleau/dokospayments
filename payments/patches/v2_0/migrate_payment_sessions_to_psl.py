# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

"""Backfill Payment Session Logs from the deprecated Payment Session doctype.

Payment Session (Pending/Success/Failed/Cancelled/Closed) is superseded by the authoritative,
append-only Payment Session Log. This copies each historical session across so existing sites keep a
continuous record. It is read-only history: statuses are set directly (not driven through the state
machine) and the attempt guards are bypassed, because a reference may legitimately have several
historical attempts including paid ones.
"""

import frappe

# Payment Session status -> (Payment Session Log status, terminal?)
STATUS_MAP = {
	"Pending": ("Started", 0),
	"Success": ("Paid", 1),
	"Failed": ("Failed", 1),
	"Cancelled": ("Abandoned", 1),
	"Closed": ("Abandoned", 1),
}


def execute():
	if not frappe.db.has_table("Payment Session") or not frappe.db.exists("DocType", "Payment Session Log"):
		return

	for session in frappe.get_all(
		"Payment Session",
		fields=[
			"name",
			"status",
			"payment_gateway",
			"payment_gateway_reference",
			"reference_doctype",
			"reference_name",
			"data",
			"error",
		],
	):
		status, terminal = STATUS_MAP.get(session.status, ("Abandoned", 1))

		# Idempotency: skip if this session was already migrated.
		if session.payment_gateway_reference and frappe.db.exists(
			"Payment Session Log",
			{
				"gateway_reference": session.payment_gateway_reference,
				"reference_doctype": session.reference_doctype,
				"reference_docname": session.reference_name,
			},
		):
			continue

		log = frappe.new_doc("Payment Session Log")
		log.flags.skip_attempt_guards = True
		log.status = status
		log.terminal = terminal
		log.payment_gateway = session.payment_gateway
		log.gateway_reference = session.payment_gateway_reference
		log.reference_doctype = session.reference_doctype
		log.reference_docname = session.reference_name
		log.latest_gateway_payload = session.data
		log.error = session.error
		try:
			log.insert(ignore_permissions=True)
		except Exception:
			frappe.log_error("Payment Session migration error", reference_name=session.name)

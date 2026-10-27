# Copyright (c) 2026, Dokos SAS and contributors
# For license information, please see license.txt

"""Guard against opening a new checkout for a reference that is already paid."""

import frappe
from frappe import _
from frappe.utils import flt

# "Completed" is set by hand when a request was settled outside the gateway.
SETTLED_PAYMENT_REQUEST_STATUSES = ("Paid", "Completed")


def is_already_paid(doctype: str, name: str) -> bool:
	"""True when the reference has nothing left to pay."""
	if not doctype or not name or not frappe.db.exists(doctype, name):
		return False

	if doctype == "Payment Request":
		return frappe.db.get_value(doctype, name, "status") in SETTLED_PAYMENT_REQUEST_STATUSES

	meta = frappe.get_meta(doctype)
	if meta.is_submittable and meta.has_field("outstanding_amount"):
		docstatus, outstanding = frappe.db.get_value(doctype, name, ["docstatus", "outstanding_amount"])
		return docstatus == 1 and flt(outstanding) <= 0

	return False


def already_paid_message() -> tuple[str, str]:
	return (
		_("Payment already received"),
		_("We have already received a payment for this request. There is nothing left to pay."),
	)


def already_paid_redirect() -> str:
	"""URL of the portal message page shown instead of a checkout."""
	title, message = already_paid_message()
	location = frappe.redirect_to_message(
		title,
		message,
		context=dict(primary_action="/me", primary_label=_("My Account"), fullpage=True),
	)
	# Outside an ajax call, redirect_to_message only sets the response location.
	return location or frappe.local.response.get("location")

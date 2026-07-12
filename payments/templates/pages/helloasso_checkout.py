# Copyright (c) 2024, Dokos SAS and Contributors
# License: MIT. See LICENSE

"""The HelloAsso disclaimer page, shown between our portal and HelloAsso's checkout.

HelloAsso costs the association nothing because *payers* tip — and they only tip if someone tells them,
which is what this page is for.

It takes a ``psl`` (a Payment Session Log's correlation id) and reads the checkout URL back off the
session. It used to take the amount, the reference and seven other fields as raw query parameters and
create the checkout intent from them — which meant anyone could edit the amount in the URL bar. The
intent now exists before the payer ever reaches this page, so there is nothing here left to tamper with.
"""

import frappe
from frappe import _

no_cache = 1


def get_context(context):
	context.no_cache = 1

	psl = frappe.form_dict.get("psl")
	session = frappe.db.get_value("Payment Session Log", {"correlation_id": psl}) if psl else None

	if not session:
		_invalid_link()

	payload = frappe.parse_json(
		frappe.db.get_value("Payment Session Log", session, "initiation_payload") or "{}"
	)
	context.payment_link = payload.get("redirectUrl")

	if not context.payment_link:
		_invalid_link()


def _invalid_link():
	frappe.redirect_to_message(_("Invalid link"), _("This link is not valid.<br>Please contact us."))
	frappe.local.flags.redirect_location = frappe.local.response.location
	raise frappe.Redirect

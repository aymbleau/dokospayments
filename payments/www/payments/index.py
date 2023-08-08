# Copyright (c) 2019, Dokos SAS and Contributors
# License: GNU General Public License v3. See license.txt


import frappe
from frappe import _
from frappe.utils import fmt_money, get_url


def get_context(context):
	context.no_cache = 1
	context.show_sidebar = False

	context.enabled_mode_of_payments = []
	reference_document = None

	if frappe.form_dict.link:
		reference_document = frappe.get_doc("Payment Request", dict(payment_key=frappe.form_dict.link))
	elif all(k in frappe.form_dict for k in ("reference_doctype","reference_name")):
		reference_document = frappe.get_doc(frappe.form_dict.reference_doctype, frappe.form_dict.reference_name)

	if not reference_document or reference_document.docstatus != 1:
		return

	if reference_document:
		context.enabled_mode_of_payments = get_modes_of_payment()

	if hasattr(reference_document, "get_payment_status"):
		reference_document.run_method("get_payment_status")

	context.reference_doctype = reference_document.doctype
	context.reference_name = reference_document.name
	context.subject = reference_document.get("subject") or reference_document.get("description")
	context.formattedAmount = fmt_money(
		reference_document.get("grand_total") or reference_document.get("amount"), currency=reference_document.get("currency")
	)

def get_modes_of_payment():
	return frappe.get_all("Mode of Payment", filters={"enabled": 1}, fields=["name", "icon"]) # TODO: better mode of payment determination (Customer / Customer Group / Selling Settings)


@frappe.whitelist(allow_guest=True)
def get_payment_url(reference_doctype, reference_name, mode_of_payment):
	reference_document = frappe.get_doc(reference_doctype, reference_name)
	payment_gateway = frappe.get_cached_value("Mode of Payment", mode_of_payment, "payment_gateway")

	if frappe.get_meta(reference_doctype).has_field("mode_of_payment"):
		reference_document.db_set("mode_of_payment", mode_of_payment)

	if frappe.get_meta(reference_doctype).has_field("payment_gateway"):
		reference_document.db_set("payment_gateway", payment_gateway)

	if frappe.get_meta(reference_doctype).has_field("payment_gateway_account"):
		reference_document.db_set("payment_gateway_account", None)

	if not payment_gateway:
		return get_url("/payment-success") # TODO: Get a page or some content from the mode of payment

	if hasattr(reference_document, "get_payment_url"):
		return reference_document.get_payment_url(payment_gateway)
	else:
		return get_url("/payment-failed")

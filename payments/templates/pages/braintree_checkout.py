# Copyright (c) 2021, Frappe Technologies Pvt. Ltd. and Contributors
# License: MIT. See LICENSE

import frappe
from frappe import _
from frappe.utils import fmt_money

from payments.payment_gateways.doctype.braintree_settings.braintree_settings import get_gateway_controller

EXPECTED_KEYS = (
	"amount",
	"title",
	"description",
	"reference_doctype",
	"reference_docname",
	"payer_name",
	"payer_email",
	"order_id",
	"currency",
)


def get_context(context):
	context.no_cache = 1

	# v2: the controller redirects here with just ?psl=<correlation_id>. Everything the checkout needs
	# comes off the Payment Session Log, so the amount can no longer be tampered with in the URL.
	if correlation_id := frappe.form_dict.get("psl"):
		set_v2_context(context, correlation_id)
		return

	# all these keys exist in form_dict
	if not set(EXPECTED_KEYS) - set(list(frappe.form_dict)):
		for key in EXPECTED_KEYS:
			context[key] = frappe.form_dict[key]

		gateway_controller = get_gateway_controller(context.reference_doctype, context.reference_docname)
		settings = frappe.get_doc("Braintree Settings", gateway_controller)

		context.formatted_amount = fmt_money(amount=context.amount, currency=context.currency)
		context.locale = frappe.local.lang
		context.header_img = frappe.db.get_value("Braintree Settings", gateway_controller, "header_img")
		context.client_token = settings.generate_token(context)

		context["customer_data"] = {}
		if context.reference_doctype == "Payment Request":
			context["customer_data"] = get_customer_data(context.reference_docname)

	else:
		frappe.redirect_to_message(_("Invalid link"), _("This link is not valid.<br>Please contact us."))
		frappe.local.flags.redirect_location = frappe.local.response.location
		raise frappe.Redirect


# @dokos: v2 checkout reads its trusted payment details from the session, not the URL.
def set_v2_context(context, correlation_id):
	"""Render the checkout page from the Payment Session Log rather than from query-string parameters."""
	from payments.controllers import PaymentController

	psl = frappe.get_doc("Payment Session Log", {"correlation_id": correlation_id})
	controller = PaymentController.for_gateway(psl.payment_gateway)
	settings = controller.settings

	tx_data = frappe.parse_json(psl.tx_data or "{}")

	context.psl = psl.correlation_id
	context.amount = psl.amount
	context.currency = psl.currency
	context.reference_doctype = psl.reference_doctype
	context.reference_docname = psl.reference_docname
	context.title = tx_data.get("payer_name")
	context.description = tx_data.get("description")
	context.payer_name = tx_data.get("payer_name")
	context.payer_email = tx_data.get("payer_email")
	context.order_id = psl.correlation_id

	context.formatted_amount = fmt_money(amount=psl.amount, currency=psl.currency)
	context.locale = frappe.local.lang
	context.header_img = settings.get("header_img")
	context.client_token = settings.generate_token(context)

	context["customer_data"] = {}
	if psl.reference_doctype == "Payment Request":
		context["customer_data"] = get_customer_data(psl.reference_docname)


# The payer completes the checkout as a guest; the session is identified by its unguessable
# correlation_id and process_sale refuses to charge the same session twice.
@frappe.whitelist(allow_guest=True)  # nosemgrep
def make_payment_v2(psl: str, nonce: str):
	"""Charge the nonce the Client SDK collected against the session identified by ``psl``."""
	from payments.controllers import PaymentController

	session = frappe.get_doc("Payment Session Log", {"correlation_id": psl})
	controller = PaymentController.for_gateway(session.payment_gateway)
	controller.psl = session
	proceeded = controller.process_sale(session, nonce)
	return {"redirect_to": proceeded.redirect_to, "message": proceeded.message}


# @dokos: Legacy v1 takes reference details from data, unlike upstream's endpoint.
# Guest-accessible for the same reason as make_payment_v2 — the payer is
# anonymous — and kept until Braintree sites have moved to the v2 flow above.
@frappe.whitelist(allow_guest=True)  # nosemgrep
def make_payment(payload_nonce: str, data: str):
	data = frappe.parse_json(data)
	data.update({"payload_nonce": payload_nonce})

	gateway_controller = get_gateway_controller(data["reference_doctype"], data["reference_docname"])
	return frappe.get_doc("Braintree Settings", gateway_controller).create_payment_request(data)


def get_customer_data(payment_request):
	pr = frappe.db.get_value(
		"Payment Request", payment_request, ["reference_doctype", "reference_name"], as_dict=True
	)
	reference = frappe.get_cached_doc(pr.reference_doctype, pr.reference_name)
	contact, address = {}, {}
	if reference.get("contact_person"):
		contact = frappe.get_cached_doc("Contact", reference.contact_person)
	if reference.get("customer_address"):
		address = frappe.get_cached_doc("Address", reference.customer_address)

	output = {}
	output["email"] = contact.get("email_id")
	output["billing-phone"] = contact.get("mobile_no") or contact.get("phone")
	output["billing-surname"] = contact.get("last_name")
	output["billing-given-name"] = contact.get("first_name")

	output["billing-street-address"] = address.get("address_line1")
	output["billing-extended-address"] = address.get("address_line2")
	output["billing-postal-code"] = address.get("pincode")
	output["billing-locality"] = address.get("city")

	return output

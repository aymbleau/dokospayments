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


# Guest checkout: buyers pay without a site account.
@frappe.whitelist(allow_guest=True)  # nosemgrep
def make_payment(payload_nonce: str, data: str, reference_doctype: str, reference_docname: str):
	data = json.loads(data)

	data.update({"payload_nonce": payload_nonce})

	gateway_controller = get_gateway_controller(reference_docname)
	data = frappe.get_doc("Braintree Settings", gateway_controller).create_payment_request(data)
	# Also reachable over GET, which Frappe does not commit, and the payment must be recorded.
	frappe.db.commit()  # nosemgrep
	return data

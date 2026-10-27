# Copyright (c) 2019, Dokos SAS and Contributors
# License: GNU General Public License v3. See license.txt


import frappe
from frappe import _
from frappe.utils import fmt_money, get_url

from payments.utils.settled import already_paid_redirect, is_already_paid

ICON_MAP = {
	"Bank Draft": "fas fa-file-invoice",
	"Cash": "fas fa-money-bill-alt",
	"Cheque": "fas fa-money-check-alt",
	"Credit Card": "far fa-credit-card",
	"Wire Transfer": "fas fa-university",
	"Other": "fas fa-coins",
}


def get_context(context):
	context.no_cache = 1
	context.show_sidebar = False

	context.enabled_mode_of_payments = []
	reference_document = get_reference_document(
		link=frappe.form_dict.link,
		reference_doctype=frappe.form_dict.reference_doctype,
		reference_name=frappe.form_dict.reference_name,
	)
	if not reference_document:
		return

	context.enabled_mode_of_payments = get_allowed_modes_of_payment(reference_document)

	if hasattr(reference_document, "get_payment_status"):
		reference_document.run_method("get_payment_status")

	if is_already_paid(reference_document.doctype, reference_document.name):
		frappe.local.flags.redirect_location = already_paid_redirect()
		raise frappe.Redirect

	if len(context.enabled_mode_of_payments) == 1:
		if payment_url := _get_payment_url(reference_document, context.enabled_mode_of_payments[0].name):
			# Single-mode auto-redirect on a GET portal request.
			frappe.db.commit()  # nosemgrep
			frappe.local.flags.redirect_location = payment_url
			raise frappe.Redirect

	context.reference_doctype = reference_document.doctype
	context.reference_name = reference_document.name
	context.subject = reference_document.get("subject") or reference_document.get("description")
	if amount := reference_document.get("grand_total") or reference_document.get("amount"):
		context.formattedAmount = fmt_money(amount, currency=reference_document.get("currency"))
	context.icon_map = ICON_MAP


def get_reference_document(link=None, reference_doctype=None, reference_name=None):
	"""Return the submitted document a payment page may act on, or None.

	A payment link carries the secret payment key of a Payment Request. A reference doctype and name
	are only accepted when the current user may read that document.
	"""
	reference_document = None
	if link:
		if not isinstance(link, str):
			return None
		if name := frappe.db.exists("Payment Request", {"payment_key": link}):
			reference_document = frappe.get_doc("Payment Request", name)
	elif reference_doctype and reference_name:
		if not isinstance(reference_doctype, str) or not isinstance(reference_name, str):
			return None
		if not frappe.db.exists("DocType", reference_doctype) or not frappe.db.exists(
			reference_doctype, reference_name
		):
			return None
		reference_document = frappe.get_doc(reference_doctype, reference_name)
		if not (
			frappe.has_permission(reference_doctype, "read", reference_document)
			or frappe.has_website_permission(reference_document)
		):
			return None

	if not reference_document or reference_document.docstatus != 1:
		return None

	return reference_document


def get_allowed_modes_of_payment(reference_document):
	"""Modes of payment offered for this document, limited to its gateway when one is set."""
	gateway = None
	if reference_document.get("payment_gateway"):
		gateway = reference_document.payment_gateway
	elif reference_document.get("mode_of_payment"):
		gateway = frappe.db.get_value(
			"Mode of Payment Account",
			dict(parent=reference_document.get("mode_of_payment"), company=reference_document.company),
			"payment_gateway",
		)

	return get_modes_of_payment(company=reference_document.get("company"), gateway=gateway)


def get_modes_of_payment(company=None, gateway=None):
	"""
	This hook should return a list of modes of payment with at least two values: `name` and `icon`
	An additional value `portal_description` can be provided for modes of payment not linked to a payment gateway
	"""
	if methods := frappe.get_hooks("authorized_modes_of_payment"):
		enabled_modes_of_payment = frappe.get_attr(methods[-1])(company)
		if gateway:
			enabled_modes_of_payment = [
				mop for mop in enabled_modes_of_payment if mop.get("payment_gateway") == gateway
			]

	else:
		fields = ["name", "name as payment_gateway"]
		if frappe.get_meta("Payment Gateway").has_field("icon"):
			fields.append("icon")
		filters = {"disabled": 0}
		if gateway:
			filters["name"] = gateway
		enabled_modes_of_payment = frappe.get_all("Payment Gateway", filters=filters, fields=fields)

	return enabled_modes_of_payment


# Public portal endpoint: a guest paying via a payment link picks a mode of payment here.
@frappe.whitelist(allow_guest=True)  # nosemgrep
def get_payment_url(
	reference_doctype: str | None = None,
	reference_name: str | None = None,
	mode_of_payment: str | None = None,
	link: str | None = None,
):
	"""Start the payment of the document behind a payment page with the chosen mode of payment.

	The document is resolved like the page does: from the payment key in ``link``, or from a
	reference the current user may read. A doctype and name alone are not enough.
	"""
	reference_document = get_reference_document(link, reference_doctype, reference_name)
	if not reference_document:
		frappe.throw(_("This payment link is not valid."), frappe.PermissionError)

	return _get_payment_url(reference_document, mode_of_payment)


def _get_payment_url(reference_document, mode_of_payment: str):
	reference_doctype, reference_name = reference_document.doctype, reference_document.name
	if is_already_paid(reference_doctype, reference_name):
		return already_paid_redirect()

	modes_of_payment = get_allowed_modes_of_payment(reference_document)
	allowed = [mop for mop in modes_of_payment if mop.name == mode_of_payment]
	if not allowed:
		frappe.throw(_("This payment method is not available for this payment."), frappe.PermissionError)

	payment_gateway = allowed[0].get("payment_gateway")

	if frappe.get_meta(reference_doctype).has_field("mode_of_payment"):
		reference_document.db_set("mode_of_payment", mode_of_payment)

	if frappe.get_meta(reference_doctype).has_field("payment_gateway"):
		reference_document.db_set("payment_gateway", payment_gateway)

	if frappe.get_meta(reference_doctype).has_field("payment_gateway_account"):
		reference_document.db_set("payment_gateway_account", None)

	if not payment_gateway:
		description = _("Please contact us to get the payment instructions")
		if descriptions := [
			mop.get("portal_description")
			for mop in modes_of_payment
			if mop.get("portal_description") and mop.name == mode_of_payment
		]:
			description = descriptions[0]

		return frappe.redirect_to_message(
			_("Payment Instructions"),
			description,
			context=dict(
				primary_action="/me",
				primary_label=_("My Account"),
				fullpage=True,
			),
		)

	# v2 gateways: bind the chosen mode/gateway to a Payment Session Log (the attempt), not to the
	# reference document, so several methods can be offered side by side and each pick is its own
	# attempt. Falls back to the v1 flow for gateways that are not yet migrated.
	from payments.utils import is_v2_gateway

	if is_v2_gateway(payment_gateway) and hasattr(reference_document, "get_tx_data"):
		from payments.controllers import PaymentController

		if _already_paid_by_open_attempt(reference_doctype, reference_name):
			return already_paid_redirect()

		tx_data = reference_document.get_tx_data()
		tx_data.mode_of_payment = mode_of_payment
		_controller, psl_name = PaymentController.initiate(tx_data, payment_gateway)
		if frappe.get_meta(reference_doctype).has_field("payment_session_log"):
			reference_document.db_set("payment_session_log", psl_name)
		return PaymentController.get_payment_url(psl_name)

	if hasattr(reference_document, "get_payment_url"):
		return reference_document.get_payment_url(payment_gateway)
	else:
		return get_url("/payment-failed")


def _already_paid_by_open_attempt(reference_doctype: str, reference_name: str) -> bool:
	"""Ask the gateway about the attempts still open before starting another one.

	A new attempt abandons the previous ones. One the customer has in fact paid, but whose return
	page never loaded, would be dropped unbooked and the customer invited to pay a second time.
	"""
	from payments.controllers import PaymentController
	from payments.types import SessionStates

	for name in frappe.get_all(
		"Payment Session Log",
		filters={
			"terminal": 0,
			"reference_doctype": reference_doctype,
			"reference_docname": reference_name,
			"gateway_reference": ("is", "set"),
		},
		pluck="name",
	):
		psl = frappe.get_doc("Payment Session Log", name)
		try:
			controller = PaymentController.for_gateway(psl.payment_gateway)
			controller.psl = psl
			controller.reconcile(psl, source="payment_page")
		except Exception:
			# The gateway not answering must not stop the customer from paying.
			frappe.log_error(
				"Payment reconciliation error", reference_doctype="Payment Session Log", reference_name=name
			)

	return bool(
		frappe.db.exists(
			"Payment Session Log",
			{
				"status": SessionStates.PAID.value,
				"reference_doctype": reference_doctype,
				"reference_docname": reference_name,
			},
		)
	)

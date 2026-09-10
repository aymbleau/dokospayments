# Copyright (c) 2024, Frappe Technologies and contributors
# For license information, please see license.txt

from urllib.parse import urlencode

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import call_hook_method, flt, get_url, get_url_to_form
from requests.exceptions import HTTPError

from payments.payment_gateways.doctype.sumup_settings.api.payouts import SumUpPayoutsAPI
from payments.payment_gateways.doctype.sumup_settings.api.transactions import SumUpTransactionsAPI
from payments.utils import (
	create_missing_custom_fields,
	create_payment_gateway,
	erpnext_app_import_guard,
)

PAYMENT_STATUSES = {"success": ["SUCCESSFUL"], "failure": ["CANCELLED", "FAILED"], "pending": ["PENDING"]}


class SumupSettings(Document):
	def on_update(self):
		create_payment_gateway("Sumup", settings="Sumup Settings")
		call_hook_method("payment_gateway_enabled", gateway="Sumup")

		if "erpnext" in frappe.get_installed_apps():
			create_custom_pos_fields()

	def get_secret_key(self):
		return self.get_password("secret_key", raise_exception=False)

	def on_payment_success(self, payment_request_doctype: str, payment_request: str):
		payment_request_doc = frappe.get_doc(payment_request_doctype, payment_request)
		payment = {}
		if transaction_code := payment_request_doc.get("transaction_reference") or (
			frappe.form_dict and frappe.form_dict.get("smp-tx-code")
		):
			payment = self.get_transaction(transaction_code)

		status = "Pending"
		reference_no = None
		if payment:
			if payment.get("status") in PAYMENT_STATUSES["success"]:
				status = "Paid"
			elif payment.get("status") in PAYMENT_STATUSES["failure"]:
				status = "Failed"

			reference_no = payment.get("id")
		elif frappe.form_dict and frappe.form_dict.get("smp-status") != "success":
			status = "Failed"

		try:
			payment_request_doc.run_method("on_payment_authorized", status=status, reference_no=reference_no)
			frappe.db.commit()  # To fix: Can currently be called from a GET method
		except Exception:
			frappe.log_error("Sumup payment entry creation error")
			frappe.db.commit()

		frappe.local.flags.redirect_location = get_url_to_form(
			payment_request_doc.reference_doctype, payment_request_doc.reference_name
		)
		raise frappe.Redirect

	def validate_transaction_currency(self, currency):
		supported_currencies = [
			"EUR",
			"GBP",
			"USD",
			"BRL",
			"CLP",
			"PLN",
			"CHF",
			"SEK",
			"CZK",
			"NOK",
			"DKK",
			"HUF",
			"BGN",
		]
		if currency not in supported_currencies:
			frappe.throw(
				_(
					"Please select another payment method. SumUp does not support transactions in currency '{0}'"
				).format(currency)
			)

	def get_transaction(self, transaction_code):
		api = self.get_transactions_api()

		try:
			response = api.get(transaction_code=transaction_code)
			items = response.get("items", [])
			return items[0] if items else {}
		except HTTPError:
			self.log_error()
			return {}

	def get_transactions_api(self):
		return SumUpTransactionsAPI(self)

	def get_payout_api(self):
		return SumUpPayoutsAPI(self)


@frappe.whitelist()
def get_sumup_payment_modes(company=None):
	"""Return Mode of Payment names linked to SumUp for the given company."""
	sumup_gateway = frappe.db.get_value(
		"Payment Gateway",
		{"gateway_settings": "Sumup Settings", "disabled": 0},
		"name",
	)
	if not sumup_gateway:
		return []

	filters = {"payment_gateway": sumup_gateway}
	if company:
		filters["company"] = company

	return frappe.get_all("Mode of Payment Account", filters=filters, pluck="parent")


@frappe.whitelist()
def get_sumup_app_link(
	total,
	currency,
	title,
	reference_name,
	reference_doctype,
	mobile_no=None,
	email=None,
):
	ref_docs = ["Payment Request", "Sales Invoice", "POS Invoice"]
	if reference_doctype not in ref_docs:
		frappe.throw(
			_("The reference document should be one of the following: {0}").format(", ".join(ref_docs))
		)

	settings = frappe.get_single("Sumup Settings")
	payment_gateway = frappe.db.get_value("Payment Gateway", dict(gateway_settings=settings.name, disabled=0))
	if not payment_gateway:
		frappe.throw(_("No active SumUp payment gateway found. Please configure the SumUp payment gateway."))

	transaction_id = reference_name
	if reference_doctype in ["Sales Invoice", "POS Invoice"]:
		payment_request = create_payment_request(
			reference_doctype=reference_doctype,
			reference_name=reference_name,
			grand_total=flt(total),
			currency=currency,
			payment_gateway=payment_gateway,
		)
		transaction_id = payment_request

	callback_url = get_url("/sumup")

	args = {
		"affiliate-key": settings.affiliate_code,
		"app-id": settings.app_id,
		"total": total,
		"currency": currency,
		"title": title,
		"skip-screen-success": "true" if settings.skip_success_screen else "false",
		"foreign-tx-id": transaction_id,
		"callback": callback_url,
	}

	if email:
		args["receipt-email"] = email

	if mobile_no:
		args["receipt-mobilephone"] = mobile_no

	frappe.db.set_value("Payment Request", transaction_id, "status", "Pending")

	return {"payment_app_url": f"sumupmerchant://pay/1.0?{urlencode(args)}", "name": transaction_id}


def create_payment_request(
	reference_doctype=None,
	reference_name=None,
	grand_total=None,
	currency=None,
	payment_gateway=None,
):
	with erpnext_app_import_guard():
		from erpnext.accounts.doctype.payment_request.payment_request import (
			get_existing_payment_request_amount,
			make_payment_request,
		)

	ref_doc = frappe.get_doc(reference_doctype, reference_name)
	existing_payment_request_amount = flt(get_existing_payment_request_amount(ref_doc))

	if (grand_total - existing_payment_request_amount) <= 0:
		return frappe.db.get_value(
			"Payment Request",
			dict(reference_doctype=reference_doctype, reference_name=reference_name, docstatus=1),
		)

	payment_request = make_payment_request(
		dt=reference_doctype,
		dn=reference_name,
		grand_total=grand_total,
		submit_doc=True,
		return_doc=True,
		mute_email=1,
		currency=currency,
		payment_gateway=payment_gateway,
	)
	return payment_request.name


def create_custom_pos_fields():
	"""Create custom fields corresponding to POS Settings and the POS invoice type."""
	# For translations
	__ = _("Request for Payment")
	__ = _("Pay with SumUp")

	request_for_payment = {
		"fieldname": "request_for_payment",
		"label": "Request for Payment",
		"fieldtype": "Button",
		"hidden": 1,
		"insert_after": "company",
	}
	# POS Settings validates that every one of its POS fields exists on the configured
	# invoice type, so the button has to be on both types it can be pointed at.  @dokos
	create_missing_custom_fields(
		{"Sales Invoice": [request_for_payment], "POS Invoice": [request_for_payment]}
	)

	if not frappe.db.exists("POS Field", {"fieldname": "request_for_payment", "parent": "POS Settings"}):
		frappe.get_doc(
			{
				"doctype": "POS Field",
				"fieldname": "request_for_payment",
				"label": "Pay with SumUp",
				"fieldtype": "Button",
				"parenttype": "POS Settings",
				"parent": "POS Settings",
				"parentfield": "invoice_fields",
			}
		).insert(ignore_permissions=True)

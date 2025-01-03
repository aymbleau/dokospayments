# Copyright (c) 2024, Frappe Technologies and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document
from frappe.utils import call_hook_method, get_url_to_form
from requests.exceptions import HTTPError

from payments.payment_gateways.doctype.sumup_settings.api.transactions import SumUpTransactionsAPI
from payments.utils import create_payment_gateway

PAYMENT_STATUSES = {
	"success": ["SUCCESSFUL"],
	"failure": ["CANCELLED", "FAILED"],
	"pending": ["PENDING"]
}

class SumupSettings(Document):
	def on_update(self):
		create_payment_gateway(
			"Sumup", settings="Sumup Settings"
		)
		call_hook_method("payment_gateway_enabled", gateway="Sumup")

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

		try:
			payment_request_doc.run_method("on_payment_authorized", status=status, reference_no=reference_no)
			frappe.db.commit() # To fix: Can currently be called from a GET method
		except Exception:
			frappe.log_error("Sumup payment entry creation error")
			frappe.db.commit()

		frappe.local.flags.redirect_location = get_url_to_form(payment_request_doc.doctype, payment_request_doc.name)
		raise frappe.Redirect


	def get_transaction(self, transaction_code):
		api = SumUpTransactionsAPI(self)

		try:
			return api.get(transaction_code=transaction_code)
		except HTTPError:
			self.log_error()
			return {}


import frappe
from payments.payment_gateways.doctype.stancer_settings.stancer_settings import StancerSettings

def execute():
	if not frappe.get_all("Stancer Settings", filters={"public_key": ("is", "set")}):
		return

	for payment_entry in frappe.get_all("Payment Entry", filters={"reference_no": ("like", "paym_%"), "docstatus":1 }, fields=["name", "paid_amount", "total_allocated_amount", "payment_request"]):
		if payment_entry.paid_amount != payment_entry.total_allocated_amount:
			continue

		if payment_entry.payment_request:
			payment_gateway = frappe.db.get_value("Payment Request", payment_entry.payment_request, "payment_gateway")
			if not payment_gateway:
				continue

			try:
				stancer_controller = frappe.db.get_value("Payment Gateway", payment_gateway, "gateway_controller")
				stancer_controller_doc: StancerSettings = frappe.get_doc("Stancer Settings", stancer_controller) # type: ignore
				stancer_controller_doc.amend_payment_with_fees(payment_entry.name)
			except Exception:
				continue
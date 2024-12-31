import frappe

from payments.utils.utils import get_payment_gateway_controller


def get_context(context):
	callback_args = frappe.form_dict

	context.payment_request = callback_args.get("foreign-tx-id")
	context.payment_status = "Pending"

	if callback_args.get("smp-status") == "success":
		context.payment_status = "Paid"
	else:
		context.payment_status = "Failed"

	if transaction_id := callback_args.get("smp-tx-code"):
		frappe.db.set_value("Payment Request", context.payment_request, "transaction_reference", transaction_id)


	if context.payment_request:
		payment_gateway = frappe.db.get_value("Payment Request", context.payment_request, "payment_gateway")
		gateway_controller = get_payment_gateway_controller(payment_gateway)
		return gateway_controller.run_method("on_payment_success", payment_request_doctype="Payment Request", payment_request=context.payment_request)

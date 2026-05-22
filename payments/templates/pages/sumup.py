import frappe


def _log_callback(callback_args):
	doc = frappe.get_doc(
		{
			"doctype": "Integration Request",
			"integration_type": "Remote",
			"integration_request_service": "Sumup",
			"data": frappe.as_json(dict(callback_args)),
			"status": "Queued",
			"reference_doctype": "Payment Request",
			"reference_docname": callback_args.get("foreign-tx-id"),
		}
	)
	doc.insert(ignore_permissions=True)
	frappe.db.commit()
	return doc.name


def get_context(context):
	callback_args = frappe.form_dict

	integration_request = _log_callback(callback_args)

	context.payment_request = callback_args.get("foreign-tx-id")
	context.payment_status = "Pending"

	if callback_args.get("smp-status") == "success":
		context.payment_status = "Paid"
	else:
		context.payment_status = "Failed"
		context.payment_failure = callback_args.get("smp-failure-cause")

	if context.payment_request:
		current_status = frappe.db.get_value("Payment Request", context.payment_request, "status")
		if current_status == "Paid":
			frappe.local.flags.redirect_location = frappe.utils.get_url_to_form(
				*frappe.db.get_value("Payment Request", context.payment_request, ["reference_doctype", "reference_name"])
			)
			raise frappe.Redirect

		if transaction_id := callback_args.get("smp-tx-code"):
			frappe.db.set_value("Payment Request", context.payment_request, "transaction_reference", transaction_id)
			frappe.db.commit()  # Transaction is a GET

		gateway_controller = frappe.get_single("Sumup Settings")
		transaction_currency = frappe.db.get_value("Payment Request", context.payment_request, "currency")
		if payment_gateway := frappe.db.get_value("Payment Gateway", dict(gateway_settings=gateway_controller.doctype, disabled=0)):
			frappe.db.set_value("Payment Request", context.payment_request, "payment_gateway", payment_gateway)
			if transaction_currency and (
				payment_gateway_account := frappe.db.get_value(
					"Payment Gateway Account",
					dict(payment_gateway=payment_gateway, currency=transaction_currency),
					["name", "payment_gateway", "payment_channel"],
					as_dict=True,
				)
			):
				frappe.db.set_value("Payment Request", context.payment_request, "payment_gateway_account", payment_gateway_account.name)

		try:
			return gateway_controller.run_method("on_payment_success", payment_request_doctype="Payment Request", payment_request=context.payment_request)
		except frappe.Redirect:
			final_status = frappe.db.get_value("Payment Request", context.payment_request, "status")
			ir_status = "Completed" if final_status == "Paid" else "Failed"
			frappe.db.set_value("Integration Request", integration_request, "status", ir_status)
			frappe.db.commit()
			raise

	else:
		frappe.local.flags.redirect_location = "/payment-failed?redirect_to=/app/payment-request"
		raise frappe.Redirect

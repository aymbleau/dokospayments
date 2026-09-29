import frappe


def execute():
	"""Book the HelloAsso payments that were collected but never recorded.

	HelloAsso ids are integers and Payment Request.set_as_paid is type-checked for str, so booking a
	successful payment raised after its Payment Session was already marked Success: the Payment
	Request stayed unpaid, without Payment Entry. Such requests are processed again in the
	background, so the migration does not depend on the HelloAsso API; process_payment re-reads the
	payment state from HelloAsso before booking anything.
	"""
	for payment_request in get_stuck_payment_requests():
		frappe.enqueue(
			"payments.patches.v2_0.retry_stuck_helloasso_payments.retry_payment_request",
			queue="long",
			enqueue_after_commit=True,
			payment_request=payment_request,
		)


def get_stuck_payment_requests():
	gateways = frappe.get_all(
		"Payment Gateway", filters={"gateway_settings": "HelloAsso Settings"}, pluck="name"
	)
	if not gateways:
		return []

	payment_requests = frappe.get_all(
		"Payment Request",
		filters={
			"docstatus": 1,
			"status": ("not in", ("Paid", "Completed", "Cancelled")),
			"payment_gateway": ("in", gateways),
			"transaction_reference": ("is", "set"),
		},
		pluck="name",
	)
	if not payment_requests:
		return []

	return frappe.get_all(
		"Payment Session",
		filters={
			"status": "Success",
			"reference_doctype": "Payment Request",
			"reference_name": ("in", payment_requests),
		},
		pluck="reference_name",
		distinct=True,
	)


def retry_payment_request(payment_request):
	payment_gateway = frappe.db.get_value("Payment Request", payment_request, "payment_gateway")
	controller = frappe.db.get_value("Payment Gateway", payment_gateway, "gateway_controller")
	frappe.get_doc("HelloAsso Settings", controller).process_payment("Payment Request", payment_request)

# Copyright (c) 2024, Dokos SAS and Contributors
# License: MIT. See LICENSE

"""The page a gateway sends the payer back to once they are done paying.

Two flows land here:

- **v2** (``?psl=<correlation_id>``): the session is re-polled against the gateway's API and the payer
  is sent on according to the *authoritative* state. The redirect itself is never treated as proof of
  payment — a payer can tamper with the query string, and plenty of payment methods (SEPA, instalments)
  are not settled by the time the browser comes back. It is only a prompt to go and ask the gateway.
- **v1** (``?payment_key=`` / ``?reference_doctype=&reference_docname=``): the legacy
  ``on_payment_success`` callback on the gateway's settings doc.
"""

import frappe
from frappe import _

from payments.utils.utils import get_payment_gateway_controller

no_cache = True


def get_context(context):
	if psl := frappe.local.form_dict.get("psl"):
		return _v2_return(psl)

	if frappe.local.form_dict.payment_key:
		if payment_request := frappe.db.get_value(
			"Payment Request", {"payment_key": frappe.local.form_dict.payment_key}
		):
			payment_gateway = frappe.db.get_value("Payment Request", payment_request, "payment_gateway")
			gateway_controller = get_payment_gateway_controller(payment_gateway)
			return gateway_controller.run_method(
				"on_payment_success",
				payment_request_doctype="Payment Request",
				payment_request=payment_request,
			)

	elif frappe.local.form_dict.reference_doctype and frappe.local.form_dict.reference_docname:
		payment_gateway = frappe.db.get_value(
			frappe.local.form_dict.reference_doctype,
			frappe.local.form_dict.reference_docname,
			"payment_gateway",
		)
		gateway_controller = get_payment_gateway_controller(payment_gateway)
		return gateway_controller.run_method(
			"on_payment_success",
			payment_request_doctype=frappe.local.form_dict.reference_doctype,
			payment_request=frappe.local.form_dict.reference_docname,
		)

	frappe.local.flags.redirect_location = "payment-success"
	raise frappe.Redirect


def _v2_return(correlation_id: str):
	"""Poll the gateway for the real state of this session, then route the payer accordingly."""
	from payments.controllers import PaymentController
	from payments.types import SessionStates

	session = frappe.db.get_value("Payment Session Log", {"correlation_id": correlation_id})
	if not session:
		frappe.local.flags.redirect_location = "/payment-failed"
		raise frappe.Redirect

	psl = frappe.get_doc("Payment Session Log", session)
	try:
		controller = PaymentController.for_gateway(psl.payment_gateway)
		controller.psl = psl
		if not psl.terminal:
			# Already-terminal sessions (settled by the webhook while the payer was still on the
			# gateway) need no poll — and polling one would be a wasted round-trip on every refresh.
			controller.reconcile(psl, source="redirect")
		psl.reload()
	except Exception:
		frappe.log_error(
			_("Payment return error"), reference_doctype="Payment Session Log", reference_name=psl.name
		)

	if psl.status == SessionStates.PAID.value:
		frappe.local.flags.redirect_location = "/payment-success"
	elif psl.terminal:
		frappe.local.flags.redirect_location = "/payment-failed"
	else:
		# Not settled yet and not a failure — a bank debit or an instalment plan still confirming.
		# Saying "paid" here would be a lie and saying "failed" would be worse.
		frappe.local.flags.redirect_location = "/payment-processing"

	raise frappe.Redirect

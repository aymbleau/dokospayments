# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

"""Unified webhook ingress for v2 gateways.

One guest endpoint per gateway (``/api/method/payments.webhooks.handle?gateway=<name>``). The raw
body is persisted *before* any processing, the signature is verified (mandatory), duplicates are
dropped by ``(gateway, event_id)``, and the actual work is enqueued so nothing state-changing runs in
the request handler. No gateway is v2 yet, so this path is dormant until Phase 2.
"""

import frappe
from frappe import _
from frappe.utils import cint

from payments.controllers import PaymentController


# Gateways POST webhooks unauthenticated; the signature is verified inside before any processing.
@frappe.whitelist(allow_guest=True)  # nosemgrep
def handle(gateway: str):
	request = frappe.request
	log = _persist_raw(gateway, request)

	controller = PaymentController.for_gateway(gateway)

	try:
		valid = controller._verify_webhook_signature(request)
	except Exception:
		valid = False
	if not valid:
		log.db_set({"status": "Rejected", "signature_valid": 0})
		frappe.throw(_("Invalid webhook signature"), frappe.PermissionError)
	log.db_set("signature_valid", 1)

	event_id, gateway_reference, _decoded = controller._parse_webhook_event(request)
	log.db_set({"event_id": event_id, "gateway_reference": gateway_reference})

	if _seen(gateway, event_id, log.name):
		log.db_set("status", "Duplicate")
		return {"status": "duplicate"}

	frappe.enqueue(
		"payments.webhooks.process",
		queue="short",
		enqueue_after_commit=True,
		log=log.name,
	)
	return {"status": "queued"}


def _persist_raw(gateway, request):
	log = frappe.get_doc(
		{
			"doctype": "Payment Webhook Log",
			"gateway": gateway,
			"status": "Received",
			"raw_headers": frappe.as_json(dict(request.headers)) if request else None,
			"raw_body": request.get_data(as_text=True) if request else None,
		}
	)
	log.insert(ignore_permissions=True)
	# Persist the raw event before any processing that might fail (webhook durability).
	frappe.db.commit()  # nosemgrep
	return log


def _seen(gateway, event_id, current_log):
	if not event_id:
		return False
	return bool(
		frappe.db.exists(
			"Payment Webhook Log",
			{
				"gateway": gateway,
				"event_id": event_id,
				"name": ["!=", current_log],
				"status": ["!=", "Rejected"],
			},
		)
	)


def process(log: str):
	"""Resolve the Payment Session Log for a persisted webhook and drive its state machine."""
	webhook_log = frappe.get_doc("Payment Webhook Log", log)
	webhook_log.db_set("attempts", cint(webhook_log.attempts) + 1)

	# The gateway is known from the ingress URL, so the controller can be resolved without first
	# finding the session log (the controller is what knows how to map an event to a session).
	controller = PaymentController.for_gateway(webhook_log.gateway)
	decoded = frappe.parse_json(webhook_log.raw_body or "{}")

	psl_name = controller.find_session_log(decoded)
	if not psl_name:
		webhook_log.db_set(
			{"status": "Failed", "error": frappe.as_json({"message": "No matching Payment Session Log"})}
		)
		return

	psl = frappe.get_doc("Payment Session Log", psl_name)
	controller.psl = psl
	try:
		controller.process_response(psl, decoded, source="webhook")
		webhook_log.db_set({"status": "Processed", "payment_session_log": psl_name})
	except Exception:
		webhook_log.db_set(
			{"status": "Failed", "error": frappe.as_json({"traceback": frappe.get_traceback()})}
		)
		raise

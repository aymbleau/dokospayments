# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

"""Unified webhook ingress for v2 gateways.

One guest endpoint per gateway (``/api/method/payments.webhooks.handle?gateway=<name>``). The raw
body is persisted *before* any processing, the signature is verified, duplicates are dropped by
``(gateway, event_id)``, and the actual work is enqueued so nothing state-changing runs in the request
handler.

An event lands in one of three buckets:

- **signed** — the signature verifies. The body is trusted and drives the state machine directly.
- **unverified** — the signature does not verify, but the gateway has no way to sign (see
  ``PaymentController._accept_unsigned_webhook``). The body is used *only* to identify the session;
  the state is then re-fetched from the gateway's API, so nothing an attacker writes is ever believed.
- **rejected** — everything else. The event is recorded and refused.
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

	trusted = True
	if not valid:
		# The signature did not verify. Unless the gateway is one that cannot sign at all, refuse.
		try:
			acceptable = controller._accept_unsigned_webhook(request)
		except Exception:
			acceptable = False
		if not acceptable:
			log.db_set({"status": "Rejected", "signature_valid": 0})
			frappe.throw(_("Invalid webhook signature"), frappe.PermissionError)
		# Accepted as a hint only: the body identifies the session, the API decides the state.
		trusted = False
		log.db_set({"status": "Unverified", "signature_valid": 0})
	else:
		log.db_set("signature_valid", 1)

	event_id, gateway_reference, _decoded = controller._parse_webhook_event(request)
	log.db_set({"event_id": event_id, "gateway_reference": gateway_reference})

	if _seen(gateway, event_id, log.name) and not _retries_booking(gateway, event_id, log.name):
		log.db_set("status", "Duplicate")
		return {"status": "duplicate"}

	frappe.enqueue(
		"payments.webhooks.process",
		queue="short",
		enqueue_after_commit=True,
		log=log.name,
		trusted=trusted,
	)
	return {"status": "queued" if trusted else "queued-unverified"}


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


def _retries_booking(gateway, event_id, current_log):
	"""Does this redelivered event belong to a paid session whose booking failed?

	Then it is not dropped: processing it again books the payment. That is what an operator does when
	they resend the event from the gateway's dashboard after fixing the cause. ``on_paid`` creates at
	most one Payment Entry per session, so a second delivery cannot book twice.
	"""
	from payments.reconcile import awaiting_booking

	sessions = frappe.get_all(
		"Payment Webhook Log",
		filters={
			"gateway": gateway,
			"event_id": event_id,
			"name": ["!=", current_log],
			"payment_session_log": ["is", "set"],
		},
		pluck="payment_session_log",
		distinct=True,
	)
	return any(awaiting_booking(name) for name in sessions)


def process(log: str, trusted: bool = True):
	"""Resolve the Payment Session Log for a persisted webhook and drive its state machine.

	When ``trusted`` is False the event's signature could not be verified (see ``handle``). The body is
	then used only to *find* the session — never to decide its state. The state comes from an
	authoritative re-fetch against the gateway's API, so a forged body cannot move a payment.
	"""
	webhook_log = frappe.get_doc("Payment Webhook Log", log)
	webhook_log.db_set("attempts", cint(webhook_log.attempts) + 1)

	# The gateway is known from the ingress URL, so the controller can be resolved without first
	# finding the session log (the controller is what knows how to map an event to a session).
	controller = PaymentController.for_gateway(webhook_log.gateway)
	decoded = controller._decode_webhook_body(webhook_log.raw_body)

	psl_name = controller.find_session_log(decoded)
	if not psl_name:
		webhook_log.db_set(
			{"status": "Failed", "error": frappe.as_json({"message": "No matching Payment Session Log"})}
		)
		return

	psl = frappe.get_doc("Payment Session Log", psl_name)
	controller.psl = psl
	try:
		if trusted:
			controller.process_response(psl, decoded, source="webhook")
		else:
			controller.reconcile(psl, source="webhook")
		webhook_log.db_set({"status": "Processed", "payment_session_log": psl_name})
	except Exception:
		webhook_log.db_set(
			{"status": "Failed", "error": frappe.as_json({"traceback": frappe.get_traceback()})}
		)
		raise

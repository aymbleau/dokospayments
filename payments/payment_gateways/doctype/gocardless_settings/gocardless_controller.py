# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

"""GoCardless v2 controller — mandate-based direct debit.

GoCardless is a two-step gateway: the customer first authorises a **mandate** through a hosted
redirect flow, and the payment is then charged against that mandate. So:

- ``_initiate`` creates a GoCardless *redirect flow* (session_token = the session's correlation_id)
  and returns its hosted URL.
- ``_start`` sends the customer there.
- On return, ``gocardless_return`` completes the flow (registering the mandate + customer) and
  charges the payment against the mandate, storing the payment id as the session's gateway_reference.
  GoCardless payments settle asynchronously (created → submitted → confirmed → paid_out over days),
  so the session moves to ``Processing`` and is finalised by the webhook / reconciler.
"""

import frappe
from frappe import _
from frappe.utils import fmt_money, get_url

from payments.controllers.payment_controller import PaymentController
from payments.payment_gateways.doctype.gocardless_settings.gocardless_payout_sync import (
	GoCardlessPayoutSync,
)
from payments.payment_gateways.doctype.gocardless_settings.webhook_events.gocardless import (
	PAYMENTS_STATUS,
)
from payments.types import FlowType, RemoteServerInitiationPayload, SessionStates

# GoCardless payment status ("Pending"/"Paid"/"Failed") → session state.
_STATE = {"Paid": SessionStates.PAID, "Failed": SessionStates.FAILED, "Pending": SessionStates.PROCESSING}

_RETURN_ENDPOINT = "/api/method/payments.payment_gateways.doctype.gocardless_settings.gocardless_controller.gocardless_return"


def _event(decoded) -> dict:
	"""Unwrap GoCardless's delivery envelope, which is ``{"events": [...]}`` — never a bare event.

	The v2 ingress is one-event-per-request: it dedups on a single event id and resolves a single
	session. GoCardless, however, may batch several events into one POST (the v1 endpoint loops over
	them). Until the ingress can fan out, we act on the first event and record the rest as unhandled
	rather than dropping them silently — the reconciler is the backstop that settles whatever a missed
	event would have settled, so nothing is left in an unknown state.
	"""
	if not isinstance(decoded, dict):
		return {}
	events = decoded.get("events")
	if not isinstance(events, list) or not events:
		# Already a bare event (a hand-built payload, or a replayed log line).
		return decoded
	if len(events) > 1:
		frappe.log_error(
			message=frappe.as_json([e.get("id") for e in events[1:]]),
			title=_("GoCardless: batched webhook, only the first event was processed"),
		)
	return events[0] or {}


class GoCardlessController(GoCardlessPayoutSync, PaymentController):
	def _should_have_mandate(self, tx_data):
		return True

	def _idempotency_key(self, psl):
		return psl.correlation_id

	# ---- initiate / start (mandate setup) ------------------------------
	def _initiate(self, psl, tx_data) -> RemoteServerInitiationPayload:
		# GoCardless payments settle over days; use the long (Mandated Charge) escalation deadline.
		psl.db_set("flow_type", FlowType.MANDATED_CHARGE.value)

		success_url = get_url(f"{_RETURN_ENDPOINT}?psl={psl.correlation_id}")
		redirect_flow = self.settings.client.redirect_flows.create(
			params={
				"description": _("Pay {0}").format(
					fmt_money(amount=tx_data.amount, currency=tx_data.currency)
				),
				"session_token": psl.correlation_id,
				"success_redirect_url": success_url,
				"metadata": {
					"psl": psl.correlation_id,
					"reference_doctype": tx_data.reference_doctype,
					"reference_name": tx_data.reference_docname,
				},
			}
		)
		return RemoteServerInitiationPayload(
			gateway_reference=getattr(redirect_flow, "id", None),
			redirect_url=getattr(redirect_flow, "redirect_url", None),
			raw={
				"redirect_flow_id": getattr(redirect_flow, "id", None),
				"redirect_url": getattr(redirect_flow, "redirect_url", None),
			},
		)

	def _start(self, psl) -> str:
		payload = frappe.parse_json(psl.initiation_payload or "{}")
		return payload.get("redirect_url")

	def complete_and_charge(self, psl, redirect_flow_id):
		"""Complete the redirect flow (mandate) and charge the payment against it."""
		redirect_flow = self.settings.client.redirect_flows.complete(
			redirect_flow_id, params={"session_token": psl.correlation_id}
		)
		reference_document = frappe.get_doc(psl.reference_doctype, psl.reference_docname)
		payment = self.settings.handle_redirect_flow(redirect_flow, reference_document)
		if payment:
			psl.db_set("gateway_reference", payment)
		# The direct debit is now submitted and confirms asynchronously.
		psl.transition(
			SessionStates.PROCESSING, source="redirect", message=_("Mandate set up, payment submitted")
		)
		return psl

	# ---- webhooks -------------------------------------------------------
	def _verify_webhook_signature(self, request) -> bool:
		"""Authenticate the delivery: HMAC-SHA256 over the raw body, keyed on the webhook secret.

		Three things were wrong here, and each on its own was fatal:

		- the secret was read from ``webhook_secret``; the field is ``webhooks_secret`` (plural), and
		  ``raise_exception=False`` turned the miss into a silent ``None``;
		- ``gocardless_pro.Webhook`` does not exist — the parser is the module
		  ``gocardless_pro.webhooks`` — so the call raised ``AttributeError``;
		- and its signature is ``parse(body, secret, signature)``, not ``(body, signature, secret)``.

		All three were swallowed by the bare ``except``, so this answered False for *every* GoCardless
		webhook ever sent. Verification could not succeed.
		"""
		from gocardless_pro import webhooks

		secret = self.settings.get_password("webhooks_secret", raise_exception=False)
		signature = request.headers.get("Webhook-Signature")
		if not secret or not signature:
			return False
		try:
			webhooks.parse(request.get_data(as_text=True), secret, signature)
			return True
		except Exception:
			return False

	def _parse_webhook_event(self, request):
		event = _event(frappe.parse_json(request.get_data(as_text=True)))
		links = event.get("links") or {}
		return event.get("id"), links.get("payment") or links.get("mandate"), event

	def _map_remote_state(self, decoded) -> SessionStates:
		action = _event(decoded).get("action")
		return _STATE.get(PAYMENTS_STATUS.get(action, "Pending"), SessionStates.PROCESSING)

	def find_session_log(self, decoded):
		links = _event(decoded).get("links") or {}
		reference = links.get("payment")
		if reference:
			return frappe.db.get_value("Payment Session Log", {"gateway_reference": reference})
		return None

	# ---- reconciler poll ------------------------------------------------
	def _fetch_remote_state(self, psl):
		if not psl.gateway_reference:
			return SessionStates.PROCESSING, {"_polled": True}
		payment = self.settings.client.payments.get(psl.gateway_reference)
		status = getattr(payment, "status", None)
		return _STATE.get(PAYMENTS_STATUS.get(status, "Pending"), SessionStates.PROCESSING), {
			"_polled": True,
			"status": status,
		}


# Public return URL GoCardless redirects the payer back to after mandate authorisation.
@frappe.whitelist(allow_guest=True)  # nosemgrep
def gocardless_return(psl: str, redirect_flow_id: str | None = None):
	"""GoCardless success_redirect_url target: complete the mandate flow and charge the payment."""
	from payments.controllers import PaymentController

	session = frappe.get_doc("Payment Session Log", {"correlation_id": psl})
	controller = PaymentController.for_gateway(session.payment_gateway)
	controller.psl = session
	try:
		controller.complete_and_charge(session, redirect_flow_id)
		frappe.local.flags.redirect_location = "/payment-success"
	except Exception:
		frappe.log_error(_("GoCardless v2 return error"))
		frappe.local.flags.redirect_location = "/payment-failed"
	raise frappe.Redirect

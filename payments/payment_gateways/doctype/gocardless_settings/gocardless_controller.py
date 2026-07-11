# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

"""GoCardless v2 controller — webhook / state / poll adapters.

GoCardless is mandate-based: a customer first authorises a mandate through a hosted redirect flow,
and only then are payments charged against it. That two-step setup does not fit the single
``initiate → redirect → webhook`` shape, so the mandate initiation (``_initiate`` / ``_start``) and
its return-flow completion are intentionally left for a follow-up and this controller is NOT yet
registered in the ``payment_v2_controllers`` hook — GoCardless stays on the v1 flow until then.

The webhook, state-mapping and reconciliation adapters below already follow the v2 contract and are
unit-tested, so wiring the mandate flow is the only remaining piece.
"""

import frappe

from payments.controllers.payment_controller import PaymentController
from payments.payment_gateways.doctype.gocardless_settings.webhook_events.gocardless import (
	PAYMENTS_STATUS,
)
from payments.types import SessionStates

# GoCardless payment status ("Pending"/"Paid"/"Failed") → session state.
_STATE = {"Paid": SessionStates.PAID, "Failed": SessionStates.FAILED, "Pending": SessionStates.PROCESSING}


class GoCardlessController(PaymentController):
	def _initiate(self, psl, tx_data):
		# GoCardless needs a mandate (hosted redirect flow) before it can charge. Wiring that flow is
		# the remaining work; until then this controller is not registered as a v2 gateway.
		raise NotImplementedError("GoCardless v2 mandate initiation is not yet wired")

	def _start(self, psl):
		raise NotImplementedError("GoCardless v2 mandate initiation is not yet wired")

	# ---- webhooks -------------------------------------------------------
	def _verify_webhook_signature(self, request) -> bool:
		import gocardless_pro

		secret = self.settings.get_password("webhook_secret", raise_exception=False)
		signature = request.headers.get("Webhook-Signature")
		if not secret or not signature:
			return False
		try:
			gocardless_pro.Webhook.parse(request.get_data(as_text=True), signature, secret)
			return True
		except Exception:
			return False

	def _parse_webhook_event(self, request):
		event = frappe.parse_json(request.get_data(as_text=True))
		links = event.get("links") or {}
		return event.get("id"), links.get("payment") or (event.get("links") or {}).get("mandate"), event

	def _map_remote_state(self, decoded) -> SessionStates:
		action = (decoded or {}).get("action")
		return _STATE.get(PAYMENTS_STATUS.get(action, "Pending"), SessionStates.PROCESSING)

	def find_session_log(self, decoded):
		links = (decoded or {}).get("links") or {}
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

# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

"""Stripe v2 controller — the reference gateway adapter for the PaymentController flow.

Uses hosted Stripe Checkout. The Payment Session Log's ``correlation_id`` is carried in the Stripe
``metadata`` (on both the Checkout Session and the PaymentIntent) so webhook events map back to the
session regardless of whether the event is a ``checkout.session.*`` or a ``payment_intent.*`` (whose
object ids differ). Signatures are verified with ``stripe.Webhook.construct_event`` — real HMAC
verification, unlike the v1 endpoint which only reconstructed the event object.
"""

import stripe
from frappe import _
from frappe.utils import get_url

from payments.controllers.payment_controller import PaymentController
from payments.payment_gateways.doctype.stripe_settings.stripe_settings import PAYMENT_STATUSES
from payments.types import RemoteServerInitiationPayload, SessionStates

# Stripe event type → session state. Anything unmapped is treated as still-processing.
_EVENT_STATE = {
	"payment_intent.succeeded": SessionStates.PROCESSING,  # settled via _map_remote_state refinement
	"payment_intent.processing": SessionStates.PROCESSING,
	"payment_intent.payment_failed": SessionStates.FAILED,
	"payment_intent.canceled": SessionStates.FAILED,
	"charge.refunded": SessionStates.REFUNDED,
}


class StripeController(PaymentController):
	def _idempotency_key(self, psl):
		return f"pi-create-{psl.correlation_id}"

	def _render_failure_message(self, psl):
		return _("The payment could not be completed.")

	# ---- initiate / start ----------------------------------------------
	def _initiate(self, psl, tx_data) -> RemoteServerInitiationPayload:
		self.settings.run_method("configure_stripe")
		metadata = {
			"psl": psl.correlation_id,
			"reference_doctype": tx_data.reference_doctype,
			"reference_name": tx_data.reference_docname,
		}
		session = self.settings.stripe.checkout.Session.create(
			mode="payment",
			line_items=[
				{
					"price_data": {
						"currency": (tx_data.currency or "").lower(),
						"product_data": {"name": tx_data.reference_docname or _("Payment")},
						"unit_amount": int(round((tx_data.amount or 0) * 100)),
					},
					"quantity": 1,
				}
			],
			payment_intent_data={"metadata": metadata},
			metadata=metadata,
			success_url=get_url(f"/payment-return?psl={psl.correlation_id}"),
			cancel_url=get_url(self.settings.get("failure_redirect_url") or "/payment-cancel"),
			idempotency_key=self._idempotency_key(psl),
		)
		return RemoteServerInitiationPayload(
			gateway_reference=session.get("id"),
			redirect_url=session.get("url"),
			raw=dict(session),
		)

	def _start(self, psl) -> str:
		import frappe

		payload = frappe.parse_json(psl.initiation_payload or "{}")
		return payload.get("url") or payload.get("redirect_url")

	# ---- webhooks -------------------------------------------------------
	def _verify_webhook_signature(self, request) -> bool:
		secret = self.settings.get_password("webhook_secret_key", raise_exception=False)
		if not secret:
			return False
		signature = request.headers.get("Stripe-Signature")
		try:
			stripe.Webhook.construct_event(request.get_data(), signature, secret)
			return True
		except Exception:
			return False

	def _parse_webhook_event(self, request):
		import frappe

		event = frappe.parse_json(request.get_data(as_text=True))
		obj = (event.get("data") or {}).get("object") or {}
		correlation = (obj.get("metadata") or {}).get("psl")
		return event.get("id"), correlation or obj.get("id"), event

	def _map_remote_state(self, decoded) -> SessionStates:
		etype = (decoded or {}).get("type", "")
		obj = ((decoded or {}).get("data") or {}).get("object") or {}

		if etype == "payment_intent.succeeded":
			return SessionStates.PAID
		if etype == "checkout.session.completed":
			return SessionStates.PAID if obj.get("payment_status") == "paid" else SessionStates.PROCESSING
		return _EVENT_STATE.get(etype, SessionStates.PROCESSING)

	def find_session_log(self, decoded):
		import frappe

		obj = ((decoded or {}).get("data") or {}).get("object") or {}
		correlation = (obj.get("metadata") or {}).get("psl")
		if correlation:
			return frappe.db.get_value("Payment Session Log", {"correlation_id": correlation})
		return super().find_session_log(decoded)

	# ---- payouts (objective 4) -----------------------------------------
	def _fetch_payout(self, gateway_payout_id) -> dict:
		"""Normalise a Stripe payout into the gateway-agnostic dict create_payout_from_data expects.

		Each balance transaction in the payout carries the real fee and net (payout-level numbers, not
		the callback-time estimate), and its ``source`` is the charge that maps back to a payment.
		"""
		from frappe.utils import flt

		self.settings.run_method("configure_stripe")
		payout = self.settings.stripe.Payout.retrieve(gateway_payout_id)
		txns = self.settings.stripe.BalanceTransaction.list(
			payout=gateway_payout_id, expand=["data.source"], limit=100
		)

		items, gross, fees, net = [], 0.0, 0.0, 0.0
		for bt in txns.get("data", []):
			if bt.get("type") not in ("charge", "payment"):
				continue
			source = bt.get("source")
			charge_id = source.get("id") if isinstance(source, dict) else source
			amount, fee, bt_net = (
				flt(bt.get("amount")) / 100,
				flt(bt.get("fee")) / 100,
				flt(bt.get("net")) / 100,
			)
			items.append(
				{
					"gateway_reference": charge_id,
					"gross_amount": amount,
					"fee_amount": fee,
					"net_amount": bt_net,
				}
			)
			gross, fees, net = gross + amount, fees + fee, net + bt_net

		return {
			"gateway_payout_id": gateway_payout_id,
			"currency": (payout.get("currency") or "").upper(),
			"payout_date": None,
			"gross_amount": gross,
			"total_fees": fees,
			"net_amount": net,
			"items": items,
			"raw": dict(payout),
		}

	# ---- reconciler poll ------------------------------------------------
	def _fetch_remote_state(self, psl):
		self.settings.run_method("configure_stripe")
		payment_intent = self.settings.get_processed_payment_intent(psl.gateway_reference)
		if not payment_intent:
			return SessionStates.PROCESSING, {"_polled": True}
		status = self.settings.get_payment_intent_status(payment_intent)
		state = {
			"Paid": SessionStates.PAID,
			"Pending": SessionStates.PROCESSING,
			"Failed": SessionStates.FAILED,
		}.get(status, SessionStates.PROCESSING)
		return state, {"_polled": True, "status": payment_intent.get("status")}

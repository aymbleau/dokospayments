# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

"""Stripe v2 controller — the reference gateway adapter for the PaymentController flow.

Uses hosted Stripe Checkout. The Payment Session Log's ``correlation_id`` is carried in the Stripe
``metadata`` (on both the Checkout Session and the PaymentIntent) so webhook events map back to the
session regardless of whether the event is a ``checkout.session.*`` or a ``payment_intent.*`` (whose
object ids differ). Signatures are verified with ``stripe.Webhook.construct_event`` — real HMAC
verification, unlike the v1 endpoint which only reconstructed the event object.
"""

from datetime import UTC, datetime

import stripe
from frappe import _
from frappe.utils import get_url

from payments.controllers.payment_controller import PaymentController
from payments.payment_gateways.doctype.stripe_settings.stripe_settings import PAYMENT_STATUSES
from payments.types import RemoteServerInitiationPayload, SessionStates
from payments.utils.currency import from_minor_units, to_minor_units

# Stripe event type → session state. Anything unmapped is treated as still-processing.
_EVENT_STATE = {
	"payment_intent.succeeded": SessionStates.PROCESSING,  # settled via _map_remote_state refinement
	"payment_intent.processing": SessionStates.PROCESSING,
	"payment_intent.payment_failed": SessionStates.FAILED,
	"payment_intent.canceled": SessionStates.FAILED,
	"charge.refunded": SessionStates.REFUNDED,
}


def _object_id(value):
	"""A Stripe field holds either an object id or, when expanded, the object itself."""
	if isinstance(value, dict):
		return value.get("id")
	return value or None


def _subscription_payer(reference_doctype, reference_docname) -> str | None:
	"""The Customer paying a Payment Request raised for a subscription, else None."""
	import frappe

	if reference_doctype != "Payment Request" or not reference_docname:
		return None
	payer = frappe.db.get_value(
		"Payment Request", reference_docname, ["party_type", "party", "subscription"], as_dict=True
	)
	if not payer or not payer.subscription or payer.party_type != "Customer":
		return None
	return payer.party


def _arrival_date(payout):
	"""Stripe dates are unix timestamps; the payout books on the day it lands in the bank."""
	from frappe.utils import getdate

	arrival = payout.get("arrival_date")
	if not arrival:
		return None
	return getdate(datetime.fromtimestamp(arrival, tz=UTC))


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
		payment_intent_data = {"metadata": metadata}
		options = {}
		if stripe_customer := self._customer_saving_the_card(tx_data):
			# A subscription renews off-session, which needs the card saved on a Stripe customer.
			payment_intent_data["setup_future_usage"] = "off_session"
			options.update(self.settings.get_future_usage_options(stripe_customer))
			options["customer"] = stripe_customer

		session = self.settings.stripe.checkout.Session.create(
			mode="payment",
			line_items=[
				{
					"price_data": {
						"currency": (tx_data.currency or "").lower(),
						"product_data": {"name": tx_data.reference_docname or _("Payment")},
						"unit_amount": to_minor_units(tx_data.amount, tx_data.currency),
					},
					"quantity": 1,
				}
			],
			payment_intent_data=payment_intent_data,
			metadata=metadata,
			success_url=get_url(f"/payment-return?psl={psl.correlation_id}"),
			cancel_url=get_url(self.settings.get("failure_redirect_url") or "/payment-cancel"),
			idempotency_key=self._idempotency_key(psl),
			**options,
		)
		return RemoteServerInitiationPayload(
			gateway_reference=session.get("id"),
			redirect_url=session.get("url"),
			raw=dict(session),
		)

	def _customer_saving_the_card(self, tx_data) -> str | None:
		"""The Stripe customer to save the card on, for a payment that opens a subscription.

		Returns None for any other payment, which then stays a guest Checkout. Saving the card is a
		convenience for the renewals: a Stripe failure here is logged and the payment goes ahead
		without it, rather than blocking the payer.
		"""
		import frappe

		from payments.payment_gateways.doctype.stripe_settings.api import StripeCustomer

		party = _subscription_payer(tx_data.reference_doctype, tx_data.reference_docname)
		if not party:
			return None

		try:
			customer_api = StripeCustomer(self.settings)
			stripe_customer = customer_api.get_or_create(party)
			stripe_customer_id = (
				stripe_customer.get("id") if isinstance(stripe_customer, dict) else stripe_customer
			)
			if stripe_customer_id:
				customer_api.register(stripe_customer_id, party)
			return stripe_customer_id
		except Exception:
			frappe.log_error(
				_("Stripe: the card of {0} cannot be saved for the renewals").format(party),
				message=frappe.get_traceback(),
				reference_doctype=tx_data.reference_doctype,
				reference_name=tx_data.reference_docname,
			)
			return None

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

	def _capture_gateway_ids(self, psl, payload) -> None:
		"""Record the charge id, which is what Stripe's payout data keys on.

		``gateway_reference`` stays the Checkout Session id (``cs_…``) — the reconciler's
		``get_processed_payment_intent`` resolves the payment through it — but a payout's balance
		transactions point at the *charge* (``ch_…``). Without this, no payout item could ever be
		matched back to its session and the clearing account would never net to zero.
		"""
		if psl.get("gateway_charge_id"):
			return

		etype = (payload or {}).get("type", "")
		obj = ((payload or {}).get("data") or {}).get("object") or {}

		charge = None
		if etype.startswith("payment_intent."):
			charge = obj.get("latest_charge")
		elif etype.startswith("charge."):
			charge = obj.get("id")

		if isinstance(charge, dict):
			charge = charge.get("id")
		if charge:
			psl.db_set("gateway_charge_id", charge)

		if etype == "payment_intent.succeeded":
			self._save_card_for_renewals(psl, obj)

	def _save_card_for_renewals(self, psl, payment_intent) -> None:
		"""Make the card saved by a subscription Checkout the one the renewals are charged on.

		Checkout attaches the card to the Stripe customer but does not make it the customer's default,
		and a renewal is only charged automatically when there is a default (see
		``can_make_immediate_payment``). The money is already taken, so a failure here is logged and
		never stops the payment from being booked.
		"""
		import frappe

		from payments.payment_gateways.doctype.stripe_settings.api import (
			StripeCustomer,
			StripePaymentMethod,
		)

		payment_intent = payment_intent or {}
		if payment_intent.get("setup_future_usage") != "off_session":
			return
		stripe_customer = _object_id(payment_intent.get("customer"))
		payment_method = payment_intent.get("payment_method")
		party = _subscription_payer(psl.reference_doctype, psl.reference_docname)
		if not (stripe_customer and payment_method and party):
			return

		try:
			if not isinstance(payment_method, dict):
				payment_method = StripePaymentMethod(self.settings).retrieve(payment_method) or {}
			payment_method_id = payment_method.get("id")
			StripeCustomer(self.settings).update_default_payment_method(stripe_customer, payment_method_id)
			self.settings.register_customer(
				stripe_customer, payment_method.get("type"), payment_method_id, party
			)
		except Exception:
			frappe.log_error(
				_("Stripe: the card of {0} could not be saved for the renewals").format(party),
				message=frappe.get_traceback(),
				reference_doctype="Payment Session Log",
				reference_name=psl.name,
			)

	# ---- payouts (objective 4) -----------------------------------------
	def _fetch_payout(self, gateway_payout_id) -> dict:
		"""Normalise a Stripe payout into the gateway-agnostic dict create_payout_from_data expects.

		Each balance transaction in the payout carries the real fee and net (payout-level numbers, not
		the callback-time estimate), and its ``source`` is the charge that maps back to a payment.
		"""
		self.settings.run_method("configure_stripe")
		payout = self.settings.stripe.Payout.retrieve(gateway_payout_id)
		currency = (payout.get("currency") or "").upper()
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
				from_minor_units(bt.get("amount"), currency),
				from_minor_units(bt.get("fee"), currency),
				from_minor_units(bt.get("net"), currency),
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
			"currency": currency,
			"payout_date": _arrival_date(payout),
			"gross_amount": gross,
			"total_fees": fees,
			"net_amount": net,
			"items": items,
			"raw": dict(payout),
		}

	def sync_payouts(self):
		"""Ingest Stripe payouts that have actually landed, and book each one exactly once.

		Driven by the scheduled ``ingest_payouts``. Only ``status=paid`` payouts are taken: an
		in-transit payout has no settled bank movement to reconcile against yet. Booking is skipped
		for a payout already booked, so re-running is safe.
		"""
		import frappe

		from payments.payouts import create_payout_from_data

		self.settings.run_method("configure_stripe")
		payouts = self.settings.stripe.Payout.list(status="paid", limit=100)

		for remote in payouts.get("data", []):
			gateway_payout_id = remote.get("id")
			if not gateway_payout_id:
				continue
			if frappe.db.exists("Payout", {"gateway_payout_id": gateway_payout_id, "docstatus": 1}):
				continue

			data = self._fetch_payout(gateway_payout_id)
			payout_name = create_payout_from_data(self.gateway, data)
			payout = frappe.get_doc("Payout", payout_name)
			if payout.docstatus != 0:
				continue

			# on_submit already books the clearing entry — booking here too would double it.
			payout.submit()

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
		if state == SessionStates.PAID:
			# The webhook may never come: the poll must save the card for the renewals as well.
			self._save_card_for_renewals(psl, payment_intent)
		return state, {"_polled": True, "status": payment_intent.get("status")}

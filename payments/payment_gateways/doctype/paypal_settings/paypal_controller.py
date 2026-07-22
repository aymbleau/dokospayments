# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

"""PayPal v2 controller — Orders v2 and Subscriptions v2.

This is a **net-new integration**, not a refactor. The v1 gateway speaks the deprecated NVP /
Express Checkout API with no webhooks and no signature verification, so it could never satisfy the
"no unknown state" objective: confirmation depended entirely on the payer making it back to the
return URL.

Here:

- ``_initiate`` creates an **Order** (or a **Subscription**, for a mandate-setup flow) carrying the
  session's ``correlation_id`` in ``custom_id``, so every later event — webhook or poll — maps back
  to the session regardless of which PayPal object id it names.
- The payer approves on PayPal and returns to ``paypal_return``, which **captures** the order. Capture
  is idempotent: PayPal deduplicates on ``PayPal-Request-Id``, and the session's own state machine
  refuses to capture an attempt that already reached a terminal state.
- Webhooks are authenticated by PayPal's ``verify-webhook-signature`` endpoint (there is no local
  HMAC), and the reconciler polls ``GET /v2/checkout/orders/{id}`` as the safety net.
"""

import frappe
from frappe import _
from frappe.utils import get_url

from payments.controllers.payment_controller import PaymentController
from payments.payment_gateways.doctype.paypal_settings.paypal_api import PayPalAPI
from payments.types import FlowType, RemoteServerInitiationPayload, SessionStates

_RETURN_ENDPOINT = (
	"/api/method/payments.payment_gateways.doctype.paypal_settings.paypal_controller.paypal_return"
)

# Order / capture status -> session state.
_ORDER_STATE = {
	"COMPLETED": SessionStates.PAID,
	"APPROVED": SessionStates.PROCESSING,  # approved but not captured yet
	"CREATED": SessionStates.STARTED,
	"SAVED": SessionStates.PROCESSING,
	"PAYER_ACTION_REQUIRED": SessionStates.PROCESSING,
	"VOIDED": SessionStates.FAILED,
}

# Subscription status -> session state (mandate setup).
_SUBSCRIPTION_STATE = {
	"ACTIVE": SessionStates.PAID,
	"APPROVED": SessionStates.PROCESSING,
	"APPROVAL_PENDING": SessionStates.STARTED,
	"SUSPENDED": SessionStates.FAILED,
	"CANCELLED": SessionStates.FAILED,
	"EXPIRED": SessionStates.FAILED,
}

# Webhook event type -> session state, for events that are decisive on their own.
_EVENT_STATE = {
	"PAYMENT.CAPTURE.COMPLETED": SessionStates.PAID,
	"CHECKOUT.ORDER.COMPLETED": SessionStates.PAID,
	"PAYMENT.CAPTURE.DENIED": SessionStates.FAILED,
	"PAYMENT.CAPTURE.DECLINED": SessionStates.FAILED,
	"PAYMENT.CAPTURE.REVERSED": SessionStates.REFUNDED,
	"PAYMENT.CAPTURE.REFUNDED": SessionStates.REFUNDED,
	"CHECKOUT.ORDER.APPROVED": SessionStates.PROCESSING,
	"BILLING.SUBSCRIPTION.ACTIVATED": SessionStates.PAID,
	"BILLING.SUBSCRIPTION.CANCELLED": SessionStates.FAILED,
	"BILLING.SUBSCRIPTION.SUSPENDED": SessionStates.FAILED,
}


class PayPalController(PaymentController):
	@property
	def api(self) -> PayPalAPI:
		if not getattr(self, "_api", None):
			self._api = PayPalAPI(self.settings)
		return self._api

	def _idempotency_key(self, psl):
		return psl.correlation_id

	def _should_have_mandate(self, tx_data) -> bool:
		"""A zero-amount transaction is an authorisation of a payment method, not a charge."""
		data = tx_data if isinstance(tx_data, dict) else (tx_data or {})
		return not data.get("amount")

	def _render_failure_message(self, psl):
		return _("The payment could not be completed.")

	# ---- initiate / start ----------------------------------------------
	def _initiate(self, psl, tx_data) -> RemoteServerInitiationPayload:
		return_url = get_url(f"{_RETURN_ENDPOINT}?psl={psl.correlation_id}")
		cancel_url = get_url(self.settings.get("redirect_to") or "/payment-cancel")

		if psl.flow_type == FlowType.MANDATE_SETUP.value:
			remote = self.api.create_subscription(
				plan_id=self.settings.get("plan_id"),
				correlation_id=psl.correlation_id,
				return_url=return_url,
				cancel_url=cancel_url,
			)
		else:
			remote = self.api.create_order(
				amount=tx_data.amount,
				currency=tx_data.currency,
				correlation_id=psl.correlation_id,
				return_url=return_url,
				cancel_url=cancel_url,
				description=tx_data.reference_docname,
			)

		return RemoteServerInitiationPayload(
			gateway_reference=remote.get("id"),
			redirect_url=_approve_link(remote),
			raw=remote,
		)

	def _start(self, psl) -> str:
		payload = frappe.parse_json(psl.initiation_payload or "{}")
		return _approve_link(payload)

	# ---- capture (the return page) --------------------------------------
	def capture(self, psl):
		"""Capture the approved order and settle the session.

		A subscription needs no capture — approving it *is* the mandate — so it is only polled.
		"""
		if psl.terminal:
			# Already settled by the webhook (or by a previous return). Never capture twice.
			return self._proceeded(psl)

		if psl.flow_type == FlowType.MANDATE_SETUP.value:
			state, payload = self._fetch_remote_state(psl)
			psl.transition(state, source="redirect")
			if state == SessionStates.PAID:
				self.on_paid(psl)
			return self._proceeded(psl)

		result = self.api.capture_order(psl.gateway_reference, correlation_id=psl.correlation_id)
		self._capture_gateway_ids(psl, result)

		state = _ORDER_STATE.get(result.get("status"), SessionStates.PROCESSING)
		psl.transition(state, source="redirect")
		if state == SessionStates.PAID:
			self.on_paid(psl)
		elif state == SessionStates.FAILED:
			self.on_failed(psl)
		return self._proceeded(psl)

	def _capture_gateway_ids(self, psl, payload) -> None:
		"""Record the capture id — it is what the transaction/fee data keys on, not the order id."""
		if psl.get("gateway_charge_id"):
			return
		if capture_id := _capture_id(payload):
			psl.db_set("gateway_charge_id", capture_id)

	# ---- webhooks -------------------------------------------------------
	def _verify_webhook_signature(self, request) -> bool:
		return self.api.verify_webhook_signature(
			headers=request.headers, body=request.get_data(as_text=True)
		)

	def _parse_webhook_event(self, request):
		event = frappe.parse_json(request.get_data(as_text=True))
		resource = event.get("resource") or {}
		return event.get("id"), resource.get("id"), event

	def _map_remote_state(self, decoded) -> SessionStates:
		etype = (decoded or {}).get("event_type", "")
		return _EVENT_STATE.get(etype, SessionStates.PROCESSING)

	def find_session_log(self, decoded):
		"""Every PayPal object we create carries the correlation id in ``custom_id``.

		This matters more here than elsewhere: an order, its capture and its refund all have
		*different* ids, so matching on the object id alone would lose the session at each step.
		"""
		if correlation := _custom_id(decoded):
			return frappe.db.get_value("Payment Session Log", {"correlation_id": correlation})
		return super().find_session_log(decoded)

	# ---- reconciler poll (the safety net) --------------------------------
	def _fetch_remote_state(self, psl):
		if not psl.gateway_reference:
			return SessionStates.PROCESSING, {"_polled": True}

		if psl.flow_type == FlowType.MANDATE_SETUP.value:
			remote = self.api.get_subscription(psl.gateway_reference)
			status = remote.get("status")
			return _SUBSCRIPTION_STATE.get(status, SessionStates.PROCESSING), {
				"_polled": True,
				"status": status,
			}

		remote = self.api.get_order(psl.gateway_reference)
		status = remote.get("status")
		self._capture_gateway_ids(psl, remote)
		return _ORDER_STATE.get(status, SessionStates.PROCESSING), {"_polled": True, "status": status}

	# ---- payouts (objective 4) -------------------------------------------
	def _fetch_payout(self, gateway_payout_id) -> dict:
		"""PayPal has no payout object: money lands in the PayPal balance and is withdrawn later.

		So a "payout" here is a **day of settled transactions**, keyed by date, read from the
		transaction-search API — which is the only place PayPal exposes the real per-transaction fee.
		``gateway_payout_id`` is the date (YYYY-MM-DD).
		"""
		from frappe.utils import flt

		start = f"{gateway_payout_id}T00:00:00-0000"
		end = f"{gateway_payout_id}T23:59:59-0000"
		result = self.api.search_transactions(start_date=start, end_date=end)

		items, gross, fees, net, currency = [], 0.0, 0.0, 0.0, None
		for detail in result.get("transaction_details", []):
			info = detail.get("transaction_info") or {}
			# Fee is negative from PayPal's perspective (money out); we book it as a positive cost.
			amount = flt((info.get("transaction_amount") or {}).get("value"))
			fee = abs(flt((info.get("fee_amount") or {}).get("value")))
			if not amount or amount < 0:
				continue  # refunds/withdrawals are not payout items

			currency = currency or (info.get("transaction_amount") or {}).get("currency_code")
			items.append(
				{
					"gateway_reference": info.get("transaction_id"),
					"gross_amount": amount,
					"fee_amount": fee,
					"net_amount": amount - fee,
				}
			)
			gross, fees, net = gross + amount, fees + fee, net + (amount - fee)

		return {
			"gateway_payout_id": gateway_payout_id,
			"currency": currency,
			"payout_date": gateway_payout_id,
			"gross_amount": gross,
			"total_fees": fees,
			"net_amount": net,
			"items": items,
			"raw": result,
		}

	def sync_payouts(self):
		"""Ingest yesterday's settled transactions and book them once.

		Yesterday, not today: PayPal's transaction search only reports settled transactions, and the
		current day is still moving.
		"""
		from frappe.utils import add_days, nowdate

		from payments.payouts import create_payout_from_data

		day = add_days(nowdate(), -1)
		if frappe.db.exists("Payout", {"gateway_payout_id": day, "docstatus": 1}):
			return

		data = self._fetch_payout(day)
		if not data["items"]:
			return

		payout = frappe.get_doc("Payout", create_payout_from_data(self.gateway, data))
		if payout.docstatus != 0:
			return

		# on_submit already books the clearing entry — booking here too would double it.
		payout.submit()


def _approve_link(payload) -> str | None:
	for link in (payload or {}).get("links") or []:
		if link.get("rel") in ("approve", "payer-action"):
			return link.get("href")
	return None


def _custom_id(decoded) -> str | None:
	"""Dig the correlation id out of whichever shape the event has."""
	resource = (decoded or {}).get("resource") or {}
	if custom := resource.get("custom_id"):
		return custom
	for unit in resource.get("purchase_units") or []:
		if custom := unit.get("custom_id"):
			return custom
	# A capture event nests the order's units under supplementary_data.
	related = ((resource.get("supplementary_data") or {}).get("related_ids")) or {}
	return related.get("custom_id")


def _capture_id(payload) -> str | None:
	for unit in (payload or {}).get("purchase_units") or []:
		for capture in ((unit.get("payments") or {}).get("captures")) or []:
			if capture.get("id"):
				return capture["id"]
	return None


# PayPal redirects the payer back here after approval; the session is identified by its unguessable
# correlation_id and capture is idempotent, so this is safe to expose to guests.
@frappe.whitelist(allow_guest=True)  # nosemgrep
def paypal_return(psl: str, **kwargs):
	"""Return URL target: capture the approved order and send the payer on."""
	from payments.controllers import PaymentController

	session = frappe.get_doc("Payment Session Log", {"correlation_id": psl})
	controller = PaymentController.for_gateway(session.payment_gateway)
	controller.psl = session
	try:
		proceeded = controller.capture(session)
		frappe.local.flags.redirect_location = proceeded.redirect_to
	except Exception:
		frappe.log_error(_("PayPal v2 capture error"))
		frappe.local.flags.redirect_location = "/payment-failed"
	raise frappe.Redirect

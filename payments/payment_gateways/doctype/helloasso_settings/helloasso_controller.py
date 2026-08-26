# Copyright (c) 2026, Dokos SAS and contributors
# For license information, please see license.txt

"""HelloAsso v2 controller — hosted checkout intent.

``_initiate`` creates a **checkout intent** carrying the session's ``correlation_id`` in ``metadata``.
HelloAsso echoes that metadata back on every notification, which is how an event maps to a session —
necessary because a checkout intent, its order and its payments all have *different* ids.

Two things make HelloAsso unlike the other gateways here:

- **Notifications carry no event id.** There is nothing to de-duplicate on, so one is synthesised from
  the event's type, object id and state (see ``_parse_webhook_event``). HelloAsso retries a failed
  delivery for up to ~48h, so without this a retry would be processed as a fresh event.
- **Only *partner* accounts get a signing key.** A plain association account cannot sign its webhooks
  at all. Rather than leave those accounts with no webhooks (and a payer stuck until the next poll),
  an unsigned event from a HelloAsso IP is accepted as a *hint*: it identifies the session, and the
  state is then re-read from the API. A forged body can therefore never move a payment.
"""

import hmac
from hashlib import sha256

import frappe
from frappe import _
from frappe.utils import add_days, add_to_date, cint, flt, get_datetime, get_url, now_datetime, today

from payments.controllers.payment_controller import PaymentController
from payments.payment_gateways.doctype.helloasso_settings.helloasso_settings import (
	get_iso_3166_1_country_code,
	validate_first_last_name,
)
from payments.types import RemoteServerInitiationPayload, SessionStates
from payments.utils.currency import to_minor_units

# HelloAsso payment state -> session state.
#
# Note this is NOT the v1 PAYMENT_STATUSES table, which files `Refunded` under *failure* — wrong: a
# refunded payment was collected first, and the accounting has to reflect that it then went back out.
_STATE = {
	"Authorized": SessionStates.PAID,
	"AuthorizedPreprod": SessionStates.PAID,
	"Corrected": SessionStates.PAID,
	"NoDonation": SessionStates.PAID,
	"Refused": SessionStates.FAILED,
	"Error": SessionStates.FAILED,
	"Canceled": SessionStates.FAILED,
	"Abandoned": SessionStates.FAILED,
	"Inconsistent": SessionStates.FAILED,
	"Refunded": SessionStates.REFUNDED,
	# Still moving: an instalment not yet due, a SEPA debit awaiting the bank, a refund in flight.
	"Pending": SessionStates.PROCESSING,
	"Unknown": SessionStates.PROCESSING,
	"Registered": SessionStates.PROCESSING,
	"Refunding": SessionStates.PROCESSING,
	"WaitingBankValidation": SessionStates.PROCESSING,
	"WaitingBankWithdraw": SessionStates.PROCESSING,
	"WaitingAuthentication": SessionStates.PROCESSING,
	"Waiting": SessionStates.PROCESSING,
	"Init": SessionStates.PROCESSING,
}

# A chargeback. It is not a refund we performed, and it must not silently rewrite the payment's state —
# somebody has to look at it.
_CONTESTED = "Contested"

# HelloAsso's published notification source addresses. This is a cheap gate on the unsigned-event path,
# not a security boundary: the boundary is that an unverified body is never read for state.
HELLOASSO_IPS = frozenset({"51.138.206.200", "4.233.135.234"})

# HelloAsso considers a checkout with no order abandoned after 45 minutes.
_ABANDON_AFTER_MINUTES = 45


class HelloAssoController(PaymentController):
	@property
	def api(self):
		if not getattr(self, "_api", None):
			self._api = self.settings.get_client()
		return self._api

	@property
	def slug(self) -> str:
		slug = self.settings.get("organization_slug")
		if not slug:
			frappe.throw(
				_(
					"The HelloAsso checkout is not fully configured: no organization is selected. Open the HelloAsso Settings and set the Organization Slug."
				)
			)
		return slug

	def _idempotency_key(self, psl):
		return psl.correlation_id

	def _render_failure_message(self, psl):
		return _("The payment could not be completed.")

	# ---- initiate / start ------------------------------------------------
	def _initiate(self, psl, tx_data) -> RemoteServerInitiationPayload:
		total = to_minor_units(tx_data.amount, tx_data.currency)
		terms = self._build_terms(total)
		# The first term is charged immediately; the rest are scheduled by HelloAsso.
		initial = total - sum(t["amount"] for t in terms)

		intent = self.api.create_checkout_intent(
			self.slug,
			{
				"totalAmount": total,
				"initialAmount": initial,
				"itemName": _item_name(tx_data),
				"backUrl": get_url("/payments"),
				"errorUrl": get_url("/payment-failed"),
				"returnUrl": get_url(f"/payment-return?psl={psl.correlation_id}"),
				"containsDonation": bool(self.settings.get("contains_donation")),
				"payer": self._build_payer(tx_data),
				"terms": terms,
				"paymentOptions": {"enableSepa": bool(self.settings.get("enable_sepa"))},
				"metadata": {
					"psl": psl.correlation_id,
					"reference_doctype": tx_data.reference_doctype,
					"reference_name": tx_data.reference_docname,
				},
			},
		)

		return RemoteServerInitiationPayload(
			gateway_reference=intent.get("id"),
			redirect_url=intent.get("redirectUrl"),
			raw=dict(intent),
		)

	def _start(self, psl) -> str:
		# Via the disclaimer page: HelloAsso is free to the association because payers tip, and they
		# only tip if they are told. The page reads the redirect URL back off the session.
		return get_url(f"/helloasso_checkout?psl={psl.correlation_id}")

	def _build_terms(self, total_cents: int) -> list[dict]:
		"""Split the total into the *scheduled* instalments (everything after the first).

		Returns [] for a single-payment checkout. The remainder from an uneven split stays in the first
		instalment, which is the one charged immediately — so the terms always sum to less than the
		total and HelloAsso's ``initialAmount + terms == totalAmount`` invariant holds exactly.
		"""
		count = cint(self.settings.get("installments")) or 1
		if count <= 1 or not total_cents:
			return []

		interval = cint(self.settings.get("installment_interval_days")) or 30
		per_term = total_cents // count

		return [{"amount": per_term, "date": add_days(today(), interval * i)} for i in range(1, count)]

	def _build_payer(self, tx_data) -> dict:
		"""Build the payer block from the transaction data.

		Deliberately *not* by reading the Sales Order / Sales Invoice behind the Payment Request: the
		payments app must not reach into ERPNext's doctypes, and TxData already carries the contact and
		the address. HelloAsso rejects placeholder names outright, hence the sanitisers.
		"""
		contact = tx_data.payer_contact or {}
		address = tx_data.payer_address or {}

		payer = {
			"firstName": validate_first_last_name(contact.get("first_name") or ""),
			"lastName": validate_first_last_name(contact.get("last_name") or ""),
			"email": contact.get("email_id") or contact.get("email"),
			"address": address.get("address_line1"),
			"city": address.get("city"),
			"zipCode": address.get("pincode"),
		}

		if country := address.get("country"):
			payer["country"] = get_iso_3166_1_country_code(country)

		# HelloAsso validates what it is given, so send only what we actually have.
		return {k: v for k, v in payer.items() if v}

	# ---- webhooks --------------------------------------------------------
	def _verify_webhook_signature(self, request) -> bool:
		secret = self.settings.get_password("webhook_signature_key", raise_exception=False)
		signature = request.headers.get("X-HA-Signature")
		if not secret or not signature:
			return False

		computed = hmac.new(secret.encode(), request.get_data(), sha256).hexdigest()
		return hmac.compare_digest(computed, signature)

	def _accept_unsigned_webhook(self, request) -> bool:
		"""Accept an unsigned event as a hint when this account has no key to sign with.

		If a signing key *is* configured, a bad signature is an attack (or a misconfiguration) and is
		refused. Only a keyless account — HelloAsso does not issue keys to non-partners — gets here,
		and even then the body is never read for state; see ``webhooks.process``.
		"""
		if self.settings.get_password("webhook_signature_key", raise_exception=False):
			return False
		return _remote_ip(request) in HELLOASSO_IPS

	def _parse_webhook_event(self, request):
		"""HelloAsso notifications have no event id, so synthesise a stable one.

		It has to be stable across HelloAsso's retries (same delivery → same id, so the retry is
		de-duplicated) yet distinct between genuinely different events for the same object (a payment
		that is authorised and later refunded must not collapse into one). Type + object + state does
		both.
		"""
		event = frappe.parse_json(request.get_data(as_text=True))
		data = event.get("data") or {}

		event_type = event.get("eventType")
		object_id = data.get("id")
		state = data.get("state")
		event_id = f"{event_type}:{object_id}:{state}" if object_id else None

		return event_id, object_id, event

	def _map_remote_state(self, decoded) -> SessionStates:
		data = (decoded or {}).get("data") or {}
		state = data.get("state")

		if state == _CONTESTED:
			# A chargeback reverses money we already booked, but HelloAsso gives us no state that the
			# session machine can express. Don't guess: hold the current state and raise it to a human.
			self._raise_chargeback_issue(decoded)
			return SessionStates(self.psl.status) if self.psl else SessionStates.PROCESSING

		return _STATE.get(state, SessionStates.PROCESSING)

	def find_session_log(self, decoded):
		if correlation := _correlation_id(decoded):
			return frappe.db.get_value("Payment Session Log", {"correlation_id": correlation})
		return super().find_session_log(decoded)

	# ---- reconciler poll (the safety net) ---------------------------------
	def _fetch_remote_state(self, psl):
		if not psl.gateway_reference:
			return SessionStates.PROCESSING, {"_polled": True}

		intent = self.api.get_checkout_intent(self.slug, psl.gateway_reference)
		order = (intent or {}).get("order") or {}
		payments = order.get("payments") or []

		if not payments:
			# No order at all: either the payer is still on HelloAsso, or they never paid. HelloAsso
			# calls it abandoned after 45 minutes — without this the session would poll until the
			# reconciler's 72h deadline and *then* be escalated as an error, which it is not.
			if _older_than_minutes(psl.creation, _ABANDON_AFTER_MINUTES):
				return SessionStates.ABANDONED, {"_polled": True, "reason": "no order after 45 minutes"}
			return SessionStates.PROCESSING, {"_polled": True}

		state = _order_state(payments)
		return state, {"_polled": True, "payments": payments}

	def _capture_gateway_ids(self, psl, payload) -> None:
		"""Record the *payment* id — the checkout intent id cannot be refunded, only a payment can."""
		if psl.get("gateway_charge_id"):
			return
		if payment_id := _first_payment_id(payload):
			psl.db_set("gateway_charge_id", payment_id)

	# ---- refunds ----------------------------------------------------------
	def _refund(self, psl, amount=None) -> dict:
		"""Refund the payment behind this session.

		HelloAsso refunds a payment in full — there is no partial refund — so ``amount`` is accepted for
		the base-class signature and ignored. The resulting ``Payment`` notification (state
		``Refunded``) is what actually moves the session; this call only asks for it.
		"""
		payment_id = psl.get("gateway_charge_id")
		if not payment_id:
			frappe.throw(_("This payment has no HelloAsso payment id to refund."))

		if amount is not None and flt(amount) != flt(psl.amount):
			frappe.throw(_("HelloAsso can only refund a payment in full."))

		return self.api.refund_payment(
			payment_id,
			comment=_("Refund of {0}").format(psl.reference_docname or psl.name),
			cancel_order=True,
		)

	# ---- helpers ----------------------------------------------------------
	def _raise_chargeback_issue(self, decoded):
		psl = self.psl
		if not psl:
			return

		if frappe.db.exists(
			"Payment Reconciliation Issue", {"payment_session_log": psl.name, "status": "Open"}
		):
			return

		frappe.get_doc(
			{
				"doctype": "Payment Reconciliation Issue",
				"issue_type": "Other",
				"status": "Open",
				"payment_gateway": psl.payment_gateway,
				"payment_session_log": psl.name,
				"reference_doctype": psl.reference_doctype,
				"reference_docname": psl.reference_docname,
				"amount": psl.amount,
				"currency": psl.currency,
				"details": _(
					"The payer disputed this payment with their bank (HelloAsso state: Contested). The money will be taken back. Reconcile it by hand."
				),
			}
		).insert(ignore_permissions=True)


def _item_name(tx_data) -> str:
	# HelloAsso caps itemName at 250 characters and rejects an empty one.
	name = tx_data.reference_docname or _("Payment")
	return name[:250]


def _order_state(payments: list[dict]) -> SessionStates:
	"""Decide the session's state from the payments on the checkout's order.

	The session tracks *the checkout*, which is settled once its first payment is authorised — even on
	an instalment plan, where the later terms are separate payments that fall due weeks later. So: if
	anything was refunded, that is the story; otherwise the first payment decides.
	"""
	states = [p.get("state") for p in payments]

	if any(s == "Refunded" for s in states):
		return SessionStates.REFUNDED

	return _STATE.get(states[0], SessionStates.PROCESSING)


def _first_payment_id(payload) -> str | None:
	"""Dig the payment id out of whichever shape we are holding — a poll result or a notification."""
	if not isinstance(payload, dict):
		return None

	# A poll of the checkout intent: {"order": {"payments": [...]}}
	for payment in ((payload.get("order") or {}).get("payments")) or []:
		if payment.get("id"):
			return payment["id"]

	# A Payment notification: {"eventType": "Payment", "data": {"id": ...}}
	if payload.get("eventType") == "Payment":
		return (payload.get("data") or {}).get("id")

	# A poll result we shaped ourselves in _fetch_remote_state.
	for payment in payload.get("payments") or []:
		if payment.get("id"):
			return payment["id"]

	return None


def _correlation_id(decoded) -> str | None:
	"""HelloAsso echoes the checkout's metadata back, but nests it differently per event type."""
	data = (decoded or {}).get("data") or {}

	for candidate in (
		decoded.get("metadata") if isinstance(decoded, dict) else None,
		data.get("metadata"),
		(data.get("order") or {}).get("metadata"),
	):
		if isinstance(candidate, dict) and candidate.get("psl"):
			return candidate["psl"]

	return None


def _remote_ip(request) -> str | None:
	if not request:
		return None
	# Frappe sits behind a proxy, so the socket address is the proxy's; the real client is the first
	# entry of X-Forwarded-For. Fall back to remote_addr when there is no proxy.
	if forwarded := request.headers.get("X-Forwarded-For"):
		return forwarded.split(",")[0].strip()
	return request.remote_addr


def _older_than_minutes(timestamp, minutes: int) -> bool:
	return now_datetime() > add_to_date(get_datetime(timestamp), minutes=minutes)

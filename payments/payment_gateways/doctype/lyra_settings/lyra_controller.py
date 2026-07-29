# Copyright (c) 2026, Dokos SAS and contributors
# For license information, please see license.txt

"""Lyra v2 controller — hosted payment link (Payment Order) redirect.

``_initiate`` creates a Lyra **payment order** (``Charge/CreatePaymentOrder``, channel URL) whose
``orderId`` is the session's ``correlation_id``; Lyra returns a hosted ``paymentURL`` the buyer is
sent to, and echoes ``orderId`` in every notification and in ``Order/Get`` — which is how an event or
a poll maps back to the session.

Settlement never trusts the browser: the return URL lands on ``/payment-return?psl=…`` which re-polls
``Order/Get``, and the scheduled reconciler polls it too. The IPN (configured once in the Lyra Back
Office Expert — Lyra has no API to register it and discourages the per-request ``ipnTargetUrl`` for
payment orders) is a signed fast-path on top of that, verified with the shop password.

A subscription payment additionally registers the buyer's card (``formAction: REGISTER_PAY``), so the
renewals that follow can be charged with nobody at the keyboard — see ``charge_saved_token``.
"""

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, flt, get_datetime, get_url, now_datetime

from payments.controllers.payment_controller import PaymentController
from payments.payment_gateways.doctype.lyra_settings.api import LyraAPIError
from payments.payment_gateways.doctype.lyra_settings.lyra_settings import (
	parse_ipn_body,
	to_minor_units,
	verify_kr_hash,
)
from payments.types import FlowType, RemoteServerInitiationPayload, SessionStates

# Lyra transaction status → session state, keyed on the detailed status (the simplified `status` is the
# fallback). AUTHORISED_TO_VALIDATE stays Processing on purpose: the funds move only once the merchant
# validates the transaction by hand, so it is not Paid.
_PAID_DETAILED = frozenset({"AUTHORISED", "CAPTURED", "ACCEPTED", "PRE_AUTHORISED"})
_FAILED_DETAILED = frozenset({"REFUSED", "ERROR", "DECLINED", "CANCELLED", "EXPIRED", "CAPTURE_FAILED"})
_RUNNING_DETAILED = frozenset(
	{
		"AUTHORISED_TO_VALIDATE",
		"WAITING_AUTHORISATION",
		"WAITING_AUTHORISATION_TO_VALIDATE",
		"UNDER_VERIFICATION",
		"WAITING_FOR_PAYMENT",
		"PENDING",
		"INITIAL",
	}
)
_STATUS = {
	"PAID": SessionStates.PAID,
	"UNPAID": SessionStates.FAILED,
	"RUNNING": SessionStates.PROCESSING,
}

# A payment order with no transaction after this long was never paid — treat it as abandoned rather
# than let the reconciler poll it until its 72h error deadline.
_ABANDON_AFTER_MINUTES = 60

# Seconds Lyra waits on its own confirmation page before redirecting the buyer back to `returnUrl`.
# Without it, the buyer is left on Lyra's page behind a manual "return to shop" button and never
# reaches `/payment-return` (so settlement waits on the reconciler / IPN). A short delay lets the buyer
# read Lyra's confirmation and gives the transaction time to settle before the return page re-polls.
# Applies to both accepted and refused payments — both land on `/payment-return`, which re-polls the
# authoritative state. Range accepted by Lyra: 0-300.
_REDIRECT_TIMEOUT_SECONDS = 3

# Pay *and* register the card, with no opt-out offered on the hosted page. Reserved for subscription
# payments: the buyer is signing up for recurring billing, so a card the renewals can be charged
# against is the point of the transaction, not a side effect. Lyra's ASK_REGISTER_PAY (consent
# checkbox) is deliberately not used here — a buyer who declined would leave a subscription that can
# never renew, which is worse than not offering the choice at this step.
_REGISTER_AND_PAY = "REGISTER_PAY"

# Merchant-initiated charge against a registered card: no buyer, no hosted page, no strong
# authentication. Lyra answers with the transaction itself rather than a form token.
_OFF_SESSION = "SILENT"


class LyraController(PaymentController):
	def _idempotency_key(self, psl):
		return psl.correlation_id

	def _render_failure_message(self, psl):
		return _("The payment could not be completed.")

	# ---- initiate / start ------------------------------------------------
	def _initiate(self, psl, tx_data) -> RemoteServerInitiationPayload:
		body = {
			"amount": to_minor_units(tx_data.amount, tx_data.currency),
			"currency": tx_data.currency,
			"orderId": psl.correlation_id,
			"channelOptions": {"channelType": "URL"},
			"returnUrl": get_url(f"/payment-return?psl={psl.correlation_id}"),
			"redirectSuccessTimeout": _REDIRECT_TIMEOUT_SECONDS,
			"redirectErrorTimeout": _REDIRECT_TIMEOUT_SECONDS,
			"metadata": {
				"psl": psl.correlation_id,
				"reference_doctype": tx_data.reference_doctype,
				"reference_name": tx_data.reference_docname,
			},
		}
		if customer := self._build_customer(tx_data):
			body["customer"] = customer

		payer = _payment_request_party(tx_data.reference_doctype, tx_data.reference_docname)
		if payer.subscription:
			body["formAction"] = _REGISTER_AND_PAY
			# Lyra has no customer object: the alias it creates is bound to whatever reference the order
			# carried, so the Customer name is what later identifies the card.
			body.setdefault("customer", {})["reference"] = payer.party

		answer = self.settings.get_charges_api().create_payment_order(body)
		return RemoteServerInitiationPayload(
			gateway_reference=answer.get("orderId") or psl.correlation_id,
			redirect_url=answer.get("paymentURL"),
			raw=dict(answer),
		)

	def _start(self, psl) -> str:
		payload = frappe.parse_json(psl.initiation_payload or "{}")
		url = payload.get("paymentURL") or payload.get("redirect_url")
		if not url:
			frappe.throw(_("Lyra did not return a payment URL for this session."))
		return url

	def _build_customer(self, tx_data) -> dict:
		"""Build Lyra's ``customer`` block from the transaction data, sending only what we have."""
		contact = tx_data.payer_contact or {}
		address = tx_data.payer_address or {}

		billing = {
			"firstName": contact.get("first_name"),
			"lastName": contact.get("last_name"),
			"address": address.get("address_line1"),
			"city": address.get("city"),
			"zipCode": address.get("pincode"),
		}
		if country := address.get("country"):
			billing["country"] = _country_code(country)
		billing = {k: v for k, v in billing.items() if v}

		customer = {}
		if email := (contact.get("email_id") or contact.get("email")):
			customer["email"] = email
		if billing:
			customer["billingDetails"] = billing
		return customer

	# ---- webhooks --------------------------------------------------------
	def _decode_webhook_body(self, raw_body):
		return parse_ipn_body(raw_body)

	def _verify_webhook_signature(self, request) -> bool:
		decoded = parse_ipn_body(request.get_data(as_text=True))
		return verify_kr_hash(
			decoded.get("kr-answer-raw"), decoded.get("kr-hash"), self.settings.get_api_password()
		)

	def _parse_webhook_event(self, request_or_decoded):
		decoded = self._as_decoded(request_or_decoded)
		answer = decoded.get("kr-answer") or {}
		order_id = _order_id(answer)
		return _synthesize_event_id(answer, order_id), order_id, decoded

	def _map_remote_state(self, decoded) -> SessionStates:
		answer = (decoded or {}).get("kr-answer") or {}
		return self._post_paid_guard(self._state_from_answer(answer))

	def find_session_log(self, decoded):
		answer = (decoded or {}).get("kr-answer") or {}
		for correlation in (_order_id(answer), _metadata_psl(answer)):
			if correlation:
				if psl := frappe.db.get_value("Payment Session Log", {"correlation_id": correlation}):
					return psl
		return super().find_session_log(decoded)

	# ---- reconciler poll (the primary settlement path) -------------------
	def _fetch_remote_state(self, psl):
		order_id = psl.gateway_reference or psl.correlation_id
		answer = self.settings.get_orders_api().get(order_id)
		transactions = answer.get("transactions") or []

		if not transactions:
			# An off-session charge was created server-to-server, so a transaction exists at Lyra whatever
			# the order lookup says. Never write one off as abandoned — let it run to its deadline and
			# escalate to a human, rather than quietly close a session that may have taken money.
			if psl.flow_type == FlowType.MANDATED_CHARGE.value:
				return SessionStates.PROCESSING, {
					"_polled": True,
					"reason": "no transaction on the order yet",
				}
			if _older_than_minutes(psl.creation, _ABANDON_AFTER_MINUTES):
				return SessionStates.ABANDONED, {"_polled": True, "reason": "no transaction after 60 minutes"}
			return SessionStates.PROCESSING, {"_polled": True}

		state = self._post_paid_guard(self._state_from_answer(answer))
		return state, {"_polled": True, "transactions": transactions}

	def _capture_gateway_ids(self, psl, payload) -> None:
		"""Record the first DEBIT transaction's uuid — that is what a refund acts on — and its card alias."""
		if not psl.get("gateway_charge_id"):
			if uuid := _first_debit_uuid(payload):
				psl.db_set("gateway_charge_id", uuid)
		self._capture_card_token(psl, payload)

	def _capture_card_token(self, psl, payload) -> None:
		"""Persist the card alias Lyra created, so later renewals can be charged off-session.

		Lyra returns it as ``paymentMethodToken`` on the transaction of a ``REGISTER_PAY`` order. It is
		kept on the session for audit and on the Customer in ``Payment Gateways References`` — the same
		table Stripe and Stancer write to, and the one ``can_make_immediate_payment`` reads to decide
		whether a payment can be taken without the buyer.

		Runs on every webhook and every poll, which re-deliver the same token, so it must stay idempotent.
		"""
		if psl.get("gateway_mandate_id"):
			return
		token = _card_token(payload)
		if not token:
			return

		# Only a subscription payment asked for registration. A shop configured for systematic
		# registration in the Back Office would hand a token back on one-off payments too, and keeping
		# that would quietly enable automatic payments for a customer who never signed up for them.
		payer = _payment_request_party(psl.reference_doctype, psl.reference_docname)
		if not payer.subscription:
			return

		psl.db_set("gateway_mandate_id", token)
		try:
			self.settings.register_card_token(payer.party, psl.payment_gateway, token)
		except Exception:
			# This runs inside settlement, before the session transitions. Losing the card costs the
			# customer a renewal; letting it abort here would cost us the Payment Entry for money Lyra
			# has already taken. The token stays on the session, so it can be replayed by hand.
			frappe.log_error(
				title=_("Lyra: could not register the card of {0}").format(payer.party),
				message=frappe.get_traceback(),
			)

	# ---- refunds ---------------------------------------------------------
	def _refund(self, psl, amount=None) -> dict:
		"""Ask Lyra to refund (or cancel, if not yet captured) the transaction behind this session.

		Lyra supports partial refunds, so ``amount`` (a decimal in the session currency) is passed
		through when given; without it the whole session amount is refunded. This only *asks* for the
		refund — the session moves to Refunded / Partially Refunded once the resulting CREDIT
		transaction is observed by the next ``Order/Get`` poll or the operation IPN (see
		``_state_from_answer``), not here.
		"""
		uuid = psl.get("gateway_charge_id")
		if not uuid:
			frappe.throw(_("This payment has no Lyra transaction to refund."))

		refund_amount = flt(amount) if amount is not None else flt(psl.amount)
		if refund_amount <= 0:
			frappe.throw(_("The refund amount must be positive."))

		return self.settings.get_transactions_api().cancel_or_refund(
			uuid,
			to_minor_units(refund_amount, psl.currency),
			psl.currency,
			comment=_("Refund of {0}").format(psl.reference_docname or psl.name),
		)

	# ---- off-session charge (card on file) -------------------------------
	def charge_saved_token(self, tx_data, token: str) -> str:
		"""Charge a registered card with nobody at the keyboard, and settle it in the same breath.

		``Charge/CreatePayment`` with a ``paymentMethodToken`` and ``formAction: SILENT`` is a
		merchant-initiated transaction: no hosted page, no strong authentication, and Lyra answers with
		the transaction itself rather than a form token. Because the outcome is therefore already known
		here, the answer goes straight through the ordinary ``process_response`` path — so a successful
		renewal has its Payment Entry booked, and its Sales Invoice marked paid, before this returns.

		The fee is not part of that: as with Stripe and Stancer, a v2 Payment Entry is booked gross and
		the commission is taken out later by the payout, never at payment time.

		Returns the gateway reference, which the Payment Request records as its transaction reference.
		"""
		transaction = self._tx_data_obj(tx_data)
		self._guard_no_charge_in_flight(transaction)

		psl = self._create_psl(tx_data, self.gateway)
		self.psl = psl
		psl.db_set({"flow_type": FlowType.MANDATED_CHARGE.value, "gateway_mandate_id": token})

		# Take ownership of the session before asking for the money. Were the call to time out after
		# Lyra had accepted the charge, a session still sitting in Created would be swept to Abandoned
		# within 30 minutes (reconcile.sweep_stale_sessions) — writing off a payment that went through.
		psl.transition(SessionStates.PROCESSING, source="system", message=_("Off-session payment requested"))
		psl.schedule_poll(now_datetime())

		try:
			answer = self.settings.get_charges_api().create_payment(
				{
					"amount": to_minor_units(transaction.amount, transaction.currency),
					"currency": transaction.currency,
					"orderId": psl.correlation_id,
					"formAction": _OFF_SESSION,
					"paymentMethodToken": token,
					"metadata": {
						"psl": psl.correlation_id,
						"reference_doctype": transaction.reference_doctype,
						"reference_name": transaction.reference_docname,
					},
				}
			)
		except LyraAPIError:
			# Lyra answered, and it answered no — so no transaction exists to chase. End the session here
			# rather than leave the reconciler polling for one until its deadline, and tell the request
			# the same way a declined card would, so it is not left looking like it is still waiting.
			psl.transition(SessionStates.FAILED, source="system", message=_("Lyra rejected the payment"))
			self.on_failed(psl)
			raise

		gateway_reference = _order_id(answer) or psl.correlation_id
		psl.db_set({"initiation_payload": frappe.as_json(answer), "gateway_reference": gateway_reference})

		# Charge/CreatePayment answers with a bare Payment object, while the mapping helpers read the
		# notification shape — where that same object sits under "kr-answer".
		self.process_response(psl, {"kr-answer": answer}, source="system")
		return gateway_reference

	def _guard_no_charge_in_flight(self, transaction) -> None:
		"""Refuse a second off-session charge while one is still running for the same request.

		Creating a session abandons every other open attempt for the reference
		(``PaymentSessionLog._close_prior_open_attempts``), which is right for a hosted checkout the
		buyer restarted. It is not right here: the attempt being abandoned may already have taken money,
		and ``Abandoned`` is terminal, so the notification settling it could never be booked.
		"""
		if frappe.db.exists(
			"Payment Session Log",
			{
				"terminal": 0,
				"flow_type": FlowType.MANDATED_CHARGE.value,
				"reference_doctype": transaction.reference_doctype,
				"reference_docname": transaction.reference_docname,
			},
		):
			frappe.throw(
				_("An automatic payment is already in progress for {0}.").format(
					transaction.reference_docname
				)
			)

	# ---- state mapping ---------------------------------------------------
	def _state_from_answer(self, answer: dict) -> SessionStates:
		"""Map a Lyra Payment / Order object (``orderStatus`` + ``transactions[]``) to a session state."""
		transactions = answer.get("transactions") or []

		# A refund (CREDIT transaction) overrides: it means money already collected is going back out.
		credited = sum(
			cint(t.get("amount"))
			for t in transactions
			if _is_credit(t) and _txn_state(t) == SessionStates.PAID
		)
		if credited > 0 and self.psl:
			original = to_minor_units(self.psl.amount, self.psl.currency)
			return SessionStates.REFUNDED if credited >= original else SessionStates.PARTIALLY_REFUNDED

		if (answer.get("orderStatus") or "").upper() == "ABANDONED":
			return SessionStates.ABANDONED

		debits = [t for t in transactions if not _is_credit(t)]

		# Lyra reverses a not-yet-captured payment by cancelling its DEBIT transaction instead of
		# issuing a CREDIT. On a session we already booked as Paid that is a full reversal (a void from
		# a refund/cancel request), not a decline — settle it as Refunded so the refund lands, rather
		# than letting the post-paid guard mistake it for a chargeback. Expiry / capture failure stay
		# genuine post-paid failures and keep going through that guard.
		if (
			self.psl
			and self.psl.status == SessionStates.PAID.value
			and any((t.get("detailedStatus") or "").upper() == "CANCELLED" for t in debits)
		):
			return SessionStates.REFUNDED

		chosen = next((t for t in debits if _txn_state(t) == SessionStates.PAID), None)
		if chosen is None and debits:
			chosen = debits[0]
		if chosen is not None:
			return _txn_state(chosen)

		return _STATUS.get((answer.get("orderStatus") or "").upper(), SessionStates.PROCESSING)

	def _post_paid_guard(self, state: SessionStates) -> SessionStates:
		"""A failure arriving after the session is Paid is a chargeback/capture problem, not a decline.

		The monotonic transition guard would silently drop Paid→Failed anyway; raise it to a human
		instead of losing it, and hold the Paid state.
		"""
		if (
			state in (SessionStates.FAILED, SessionStates.ERROR)
			and self.psl
			and self.psl.status == SessionStates.PAID.value
		):
			self._raise_contested_issue()
			return SessionStates.PAID
		return state

	def _as_decoded(self, request_or_decoded) -> dict:
		if hasattr(request_or_decoded, "get_data"):
			return parse_ipn_body(request_or_decoded.get_data(as_text=True))
		return request_or_decoded or {}

	def _raise_contested_issue(self):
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
					"Lyra reported a failure on an already-paid payment (chargeback or capture problem). Reconcile it by hand."
				),
			}
		).insert(ignore_permissions=True)


def _txn_state(txn: dict) -> SessionStates:
	detailed = (txn.get("detailedStatus") or "").upper()
	if detailed in _PAID_DETAILED:
		return SessionStates.PAID
	if detailed in _FAILED_DETAILED:
		return SessionStates.FAILED
	if detailed in _RUNNING_DETAILED:
		return SessionStates.PROCESSING
	return _STATUS.get((txn.get("status") or "").upper(), SessionStates.PROCESSING)


def _is_credit(txn: dict) -> bool:
	return (txn.get("operationType") or "DEBIT").upper() == "CREDIT"


def _order_id(answer: dict) -> str | None:
	return (answer.get("orderDetails") or {}).get("orderId") or answer.get("orderId")


def _metadata_psl(answer: dict) -> str | None:
	meta = answer.get("metadata") or (answer.get("orderDetails") or {}).get("metadata") or {}
	return meta.get("psl") if isinstance(meta, dict) else None


def _synthesize_event_id(answer: dict, order_id: str | None) -> str | None:
	"""Lyra IPNs carry no event id. Build one that is stable across retries but distinct across changes.

	kr-answer embeds ``serverDate``, so kr-hash is not retry-stable — a transaction's
	uuid+status+detailedStatus is. Falls back to the order-level status when no transaction is present.
	"""
	transactions = answer.get("transactions") or []
	if transactions:
		latest = transactions[-1]
		if uuid := latest.get("uuid"):
			return f"{uuid}:{latest.get('status')}:{latest.get('detailedStatus')}"
	if order_id:
		return f"{order_id}:{answer.get('orderStatus')}:{answer.get('orderCycle')}"
	return None


def _payment_object(payload) -> dict:
	"""The Lyra Payment object inside a payload, whether or not a notification envelope wraps it.

	A poll and an off-session charge hand over the object itself; an IPN nests it under ``kr-answer``.
	"""
	if not isinstance(payload, dict):
		return {}
	answer = payload.get("kr-answer") if "kr-answer" in payload else payload
	return answer if isinstance(answer, dict) else {}


def _first_debit_uuid(payload) -> str | None:
	for txn in _payment_object(payload).get("transactions") or []:
		if not _is_credit(txn) and txn.get("uuid"):
			return txn["uuid"]
	return None


def _card_token(payload) -> str | None:
	"""The card alias carried by the payment's own (DEBIT) transaction, if the card was registered."""
	for txn in _payment_object(payload).get("transactions") or []:
		if not _is_credit(txn) and txn.get("paymentMethodToken"):
			return txn["paymentMethodToken"]
	return None


def _payment_request_party(reference_doctype, reference_docname) -> frappe._dict:
	"""The Customer and Subscription behind a Payment Request; empty for anything else.

	A v2 session always references the Payment Request rather than the business document underneath
	it (see ``PaymentRequest.get_tx_data``), so this one lookup answers both questions card-on-file
	asks: whose card is this, and is the payment part of a subscription.
	"""
	if reference_doctype != "Payment Request" or not reference_docname:
		return frappe._dict()

	party = frappe.db.get_value(
		"Payment Request", reference_docname, ["party_type", "party", "subscription"], as_dict=True
	)
	if not party or party.party_type != "Customer" or not party.party:
		return frappe._dict()
	return party


def _country_code(country: str) -> str | None:
	"""Frappe's Country.code is the ISO 3166-1 alpha-2 code (lower-case); Lyra wants it upper-case."""
	code = frappe.db.get_value("Country", country, "code")
	return code.upper() if code else None


def _older_than_minutes(timestamp, minutes: int) -> bool:
	return now_datetime() > add_to_date(get_datetime(timestamp), minutes=minutes)


# ---- payout reconciliation (JRFI) --------------------------------------------------------------------
def ingest_jrfi(gateway: str, content: str, submit: bool = False) -> dict:
	"""Turn one JRFI settlement file into a Payout and report what happened.

	The JRFI is the source of truth for the settlement fees, so a file whose FIN totals do not reconcile
	with its DETAIL lines is rejected outright (``assert_settlement_reconciles`` throws a detailed,
	itemised error) rather than booked with a wrong split. Otherwise it stages a draft Payout
	(idempotent on the wire reference) and books it only when ``submit`` is set — through
	``payout.submit()``, whose ``on_submit`` posts the single reconciliation Journal Entry; never the
	explicit ``book_payout_journal_entry`` (which would double-book — see the shared payout bug).
	"""
	from payments.payment_gateways.doctype.lyra_settings.jrfi_parser import (
		assert_settlement_reconciles,
		parse_jrfi,
	)
	from payments.payouts import create_payout_from_data

	try:
		data = parse_jrfi(content)
		assert_settlement_reconciles(data)
	except ValueError as exc:
		frappe.throw(str(exc).replace("\n", "<br>"), title=_("JRFI could not be imported"))

	already_imported = bool(frappe.db.get_value("Payout", {"gateway_payout_id": data["gateway_payout_id"]}))
	payout = frappe.get_doc("Payout", create_payout_from_data(gateway, data))

	if not already_imported and submit and payout.docstatus == 0:
		payout.submit()

	matched = sum(1 for item in payout.items if item.payment_session_log)
	return {
		"payout": payout.name,
		"already_imported": already_imported,
		"booked": payout.docstatus == 1,
		"items": len(payout.items),
		"matched": matched,
		"unmatched": len(payout.items) - matched,
	}

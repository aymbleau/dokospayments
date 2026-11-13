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
from frappe.utils import (
	add_to_date,
	cint,
	flt,
	format_datetime,
	get_datetime,
	get_url,
	now_datetime,
	time_diff_in_hours,
)

from payments.controllers.payment_controller import PaymentController
from payments.payment_gateways.doctype.lyra_settings.api import LyraAPIError
from payments.payment_gateways.doctype.lyra_settings.lyra_settings import (
	settlement_file_filters,
	_PLAIN_FILE_DAYS,
	parse_ipn_body,
	verify_kr_hash,
)
from payments.payments.doctype.payment_reconciliation_issue.payment_reconciliation_issue import (
	PaymentReconciliationIssue,
)
from payments.payouts import settlement_accounts_ready
from payments.types import FlowType, RemoteServerInitiationPayload, SessionStates
from payments.utils.currency import to_minor_units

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

# No opt-out: ASK_REGISTER_PAY's consent checkbox is skipped since a declined subscription could never renew.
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
			# Nothing has been submitted: the buyer is still on Lyra's page, or is back from it without
			# having paid. Not Processing — that state says a payment is on its way, and it is what the
			# return page turns into "we have received your payment".
			return SessionStates.STARTED, {"_polled": True, "reason": "no transaction on the order yet"}

		state = self._post_paid_guard(self._state_from_answer(answer))
		return state, {"_polled": True, "transactions": transactions}

	def _capture_gateway_ids(self, psl, payload) -> None:
		"""Record the first DEBIT transaction's uuid — that is what a refund acts on — and its card alias."""
		if not psl.get("gateway_charge_id"):
			if uuid := _first_debit_uuid(payload):
				psl.db_set("gateway_charge_id", uuid)
		self._capture_card_token(psl, payload)

	def _capture_card_token(self, psl, payload) -> None:
		"""Persist the paymentMethodToken from a REGISTER_PAY transaction, on the session and the Customer.

		Idempotent: a webhook and a poll redeliver the same token.
		"""
		if psl.get("gateway_mandate_id"):
			return
		token = _card_token(payload)
		if not token:
			return

		# Only keep tokens from subscription payments — a systematic-registration shop could hand one back
		# on a one-off payment too.
		payer = _payment_request_party(psl.reference_doctype, psl.reference_docname)
		if not payer.subscription:
			return

		psl.db_set("gateway_mandate_id", token)
		try:
			self.settings.register_card_token(payer.party, psl.payment_gateway, token)
		except Exception:
			# Don't abort settlement over this — money is already taken. The token stays on the session
			# for a manual retry.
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

	def _refund_is_void(self, refund_result: dict) -> bool:
		"""CancelOrRefund answers with a new CREDIT transaction for a refund, and with the original DEBIT
		transaction, now CANCELLED, for a void."""
		return (
			not _is_credit(refund_result)
			and (refund_result.get("detailedStatus") or "").upper() == "CANCELLED"
		)

	# ---- off-session charge (card on file) -------------------------------
	def charge_saved_token(self, tx_data, token: str) -> str:
		"""Charge a registered card off-session and settle synchronously — Lyra answers with the
		transaction itself, not a form token, so the answer goes straight through ``process_response``.

		Fee stays at gross, like Stripe/Stancer — booked later at payout, not here.
		"""
		transaction = self._tx_data_obj(tx_data)
		self._guard_no_charge_in_flight(transaction)

		psl = self._create_psl(tx_data, self.gateway)
		self.psl = psl
		psl.db_set({"flow_type": FlowType.MANDATED_CHARGE.value, "gateway_mandate_id": token})

		# Commit the session before asking for the money. An error other than a refusal (a timeout, most
		# of all) propagates out of the caller's transaction and would roll the row back entirely,
		# leaving a charge Lyra may have accepted with no trace of it at all.
		psl.transition(SessionStates.PROCESSING, source="system", message=_("Off-session payment requested"))
		psl.schedule_poll(now_datetime())
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit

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
			# Lyra refused outright — no transaction to chase, so fail now instead of leaving the
			# reconciler polling for one.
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
		"""Refuse to charge while any attempt for the same reference is still open.

		Creating a session abandons every other open attempt for the reference
		(``PaymentSessionLog._close_prior_open_attempts``, which does not filter on flow type). That is
		right for a buyer restarting a checkout, and wrong here: the attempt being abandoned may be a
		hosted checkout the buyer is paying right now, or an earlier charge that already took money —
		and ``Abandoned`` is terminal, so whatever settles it could never be booked.
		"""
		if frappe.db.exists(
			"Payment Session Log",
			{
				"terminal": 0,
				"reference_doctype": transaction.reference_doctype,
				"reference_docname": transaction.reference_docname,
			},
		):
			frappe.throw(_("A payment is already in progress for {0}.").format(transaction.reference_docname))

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
		PaymentReconciliationIssue.open_for_session(
			psl,
			_(
				"Lyra reported a failure on an already-paid payment (chargeback or capture problem). Reconcile it by hand."
			),
		)

	# ---- payout reconciliation (JRFI): scheduled pull via Dokos Data Hub -
	def sync_payouts(self):
		"""Book every JRFI file Dokos Data Hub fetched and captured (status ``Captured``).

		DDH is transport only here: the Lyra connection is flagged Transport Only and its mapping has
		no target DocType, so each fetched file stops at ``Captured`` and this sweep is what turns it
		into a Payout, then closes it as ``Completed`` so it is never read twice. Sites without DDH
		keep the manual "Import settlement file (JRFI)" button as their path.
		"""
		connection = self.settings.get("ddh_connection")
		if not connection or not frappe.db.exists("DocType", "DDH Inbound File"):
			return

		if not settlement_accounts_ready(self.gateway):
			# Nowhere to book: every file would go Failed and raise its own issue. Left Captured they
			# queue, and the first sweep that has the accounts books the lot — which is why the
			# connection can be created enabled before the accounts exist. The wait is not free
			# though, so say so somewhere the merchant will actually look.
			self._warn_settlement_held(connection)
			return

		pending = frappe.get_all(
			"DDH Inbound File",
			filters=settlement_file_filters(connection, "Captured"),
			order_by="fetched_at asc",
			pluck="name",
			limit=_MAX_FILES_PER_SWEEP,
		)
		for inbound_file in pending:
			try:
				self._ingest_settlement_file(inbound_file)
			except Exception:
				# The per-file handler itself failed (stale doc, dropped connection). Keep the sweep
				# going: an untouched file stays Captured and the next sweep retries it.
				frappe.db.rollback()
				frappe.log_error(
					"Lyra settlement sweep error",
					reference_doctype="DDH Inbound File",
					reference_name=inbound_file,
				)

	def _ingest_settlement_file(self, inbound_file: str) -> None:
		inbound = frappe.get_doc("DDH Inbound File", inbound_file)
		try:
			with inbound.get_file_stream() as stream:
				raw = stream.read()
		except Exception:
			# Transport failure, not a bad file: leave it Captured so the next sweep picks it up, rather
			# than parking it in Failed, which only a manual DDH retry clears. Past the window Lyra
			# serves it uncompressed no retry can succeed, and since the sweep takes the oldest files
			# first, leaving it Captured would block every newer file behind it.
			error = frappe.get_traceback()
			if time_diff_in_hours(now_datetime(), inbound.fetched_at) > _PLAIN_FILE_DAYS * 24:
				inbound.set_status("Failed", error_message=error)
				self._raise_settlement_issue(inbound, error)
				frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
				return
			frappe.log_error(
				"Lyra settlement file unreadable",
				reference_doctype="DDH Inbound File",
				reference_name=inbound_file,
			)
			return

		# ingest_payouts() sweeps every gateway in one call; a savepoint keeps a failure here from
		# rolling back a Payout another gateway already submitted earlier in the same run.
		frappe.db.savepoint("lyra_jrfi_sweep")
		try:
			payout = ingest_jrfi(self.gateway, raw.decode("utf-8-sig"), submit=True)["payout"]
			_assert_payout_booked(payout)
		except Exception:
			error = frappe.get_traceback()
			frappe.db.rollback(save_point="lyra_jrfi_sweep")
			inbound.reload()
			inbound.set_status("Failed", error_message=error)
			self._raise_settlement_issue(inbound, error)
		else:
			inbound.reload()
			inbound.set_status("Completed", error_message="")
			frappe.db.set_value(
				"Payment Reconciliation Issue",
				{
					"reference_doctype": "DDH Inbound File",
					"reference_docname": inbound.name,
					"status": "Open",
				},
				"status",
				"Resolved",
			)

		# Each file is committed on its own: a rollback on file N must not discard the payout booked
		# from file N-1 in the same sweep.
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit

	def _raise_settlement_issue(self, inbound, error: str) -> None:
		PaymentReconciliationIssue.open_once(
			{"reference_doctype": "DDH Inbound File", "reference_docname": inbound.name},
			_(
				"Lyra settlement file {0} could not be booked. Fix the cause and retry the DDH Inbound "
				"File within {1} days of its arrival, while Lyra still serves it uncompressed; after "
				'that it has to be re-imported by hand with the "Import settlement file (JRFI)" button.'
			).format(inbound.file_name, _PLAIN_FILE_DAYS)
			+ "\n\n"
			+ error,
			payment_gateway=self.gateway,
		)

	def _warn_settlement_held(self, connection: str) -> None:
		"""Surface a sweep that has been held back long enough to put files at risk.

		The hold itself writes nothing anywhere, so without this its only symptom is a panel on a
		settings form nobody reopens — while the files it is protecting quietly age out of the window
		in which the pull can still read them.
		"""
		oldest = frappe.db.get_value(
			"DDH Inbound File",
			settlement_file_filters(connection, "Captured"),
			"fetched_at",
			order_by="fetched_at asc",
		)
		if not oldest or time_diff_in_hours(now_datetime(), oldest) < _HELD_FILE_WARNING_HOURS:
			return

		PaymentReconciliationIssue.open_once(
			{"reference_doctype": "DDH Connection", "reference_docname": connection},
			_(
				"Lyra settlement files have been waiting since {0} because the {1} Mode of Payment "
				"Account has no accounts to book them to. Set its default, clearing and fee accounts: "
				"the next nightly sweep then books the whole backlog. Files Lyra served more than {2} "
				"days ago can no longer be pulled and have to be imported by hand."
			).format(format_datetime(oldest), self.gateway, _PLAIN_FILE_DAYS),
			payment_gateway=self.gateway,
		)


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
	"""The card alias carried by the payment's own (DEBIT) transaction, once that transaction is paid.

	A refused REGISTER_PAY can still carry a token; keeping it would offer the customer automatic
	payments against a card that was never successfully charged.
	"""
	for txn in _payment_object(payload).get("transactions") or []:
		if not _is_credit(txn) and txn.get("paymentMethodToken") and _txn_state(txn) == SessionStates.PAID:
			return txn["paymentMethodToken"]
	return None


def _payment_request_party(reference_doctype, reference_docname) -> frappe._dict:
	"""The Customer and Subscription behind a Payment Request; empty for anything else."""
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

	# docstatus alone carries the idempotency: a wire already booked stays booked, while a draft left
	# behind by the manual import (submit=False) is exactly what the scheduled sweep is here to finish.
	if submit and payout.docstatus == 0:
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


# Each file opens its own SFTP session, so an unbounded backlog could run the daily job past its
# timeout. The per-file commit keeps the sweep resumable: a larger backlog finishes over more days.
_MAX_FILES_PER_SWEEP = 50

# Files land nightly and book on the next daily run, so a held file is normally hours old. Warn well
# inside `_PLAIN_FILE_DAYS`, while there is still time to set the accounts and sweep the backlog.
_HELD_FILE_WARNING_HOURS = 48


def _assert_payout_booked(payout: str) -> None:
	"""Fail unless the wire really reached the ledger.

	``Payout.on_submit`` stamps "Booked" even when ``book_payout_journal_entry`` finds no accounts to
	post to. Run by hand that is visible; run unattended by the sweep it would settle a wire with no
	ledger entry at all, so the Journal Entry is what counts as booked here.
	"""
	if not frappe.db.get_value("Payout", payout, "journal_entry"):
		frappe.throw(
			_(
				"Payout {0} carries no reconciliation Journal Entry. Check the Lyra Mode of Payment "
				"Account (clearing, fee and tax accounts, cost center) and the gateway Bank Account, "
				"then retry the file."
			).format(payout)
		)

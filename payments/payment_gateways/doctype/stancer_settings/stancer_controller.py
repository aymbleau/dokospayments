# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

"""Stancer v2 controller — hosted payment-intent redirect.

The Payment Session Log's ``correlation_id`` is sent as the Stancer ``order_id``, so webhook events
(which carry the payment/intent ``order_id``) map back to the session. Signatures are verified with
Stancer's timestamped HMAC.
"""

import hmac
from datetime import datetime, timezone

import frappe
from frappe import _
from frappe.utils import add_days, flt, fmt_money, get_url, getdate, nowdate

from payments.controllers.payment_controller import PaymentController
from payments.payment_gateways.doctype.stancer_settings.api import StancerPaymentIntent
from payments.payment_gateways.doctype.stancer_settings.stancer_settings import (
	PAYMENT_STATUSES,
	sanitize_stancer_description,
	sanitize_stancer_order_id,
	validate_stancer_currency,
	validate_stancer_return_url,
)
from payments.payments.doctype.payment_reconciliation_issue.payment_reconciliation_issue import (
	PaymentReconciliationIssue,
)
from payments.types import RemoteServerInitiationPayload, SessionStates
from payments.utils.currency import from_minor_units, to_minor_units

# Payouts and disputes older than this are history: ingesting them on the first sweep would raise
# issues, and notify accountants, about years of closed periods.
PAYOUT_LOOKBACK_DAYS = 90


class StancerController(PaymentController):
	def _idempotency_key(self, psl):
		return psl.correlation_id

	# ---- initiate / start ----------------------------------------------
	def _initiate(self, psl, tx_data) -> RemoteServerInitiationPayload:
		intent = StancerPaymentIntent(
			description=sanitize_stancer_description(tx_data.reference_docname),
			amount=to_minor_units(tx_data.amount, tx_data.currency),
			currency=validate_stancer_currency(tx_data.currency),
			order_id=sanitize_stancer_order_id(psl.correlation_id),
			return_url=validate_stancer_return_url(get_url(f"/payment-return?psl={psl.correlation_id}")),
			methods_allowed=self.settings.get_payment_methods(),
		)
		created = self.settings.get_payment_intents_api().create(data=dict(**intent))
		return RemoteServerInitiationPayload(
			gateway_reference=created.get("id"), redirect_url=created.get("url"), raw=dict(created)
		)

	def _start(self, psl) -> str:
		payload = frappe.parse_json(psl.initiation_payload or "{}")
		return payload.get("url") or payload.get("redirect_url")

	# ---- webhooks -------------------------------------------------------
	def _verify_webhook_signature(self, request) -> bool:
		from payments.payment_gateways.doctype.stancer_settings import compute, parse

		secret = self.settings.get_password("webhook_secret_key", raise_exception=False)
		signature = request.headers.get("Stancer-Signature")
		if not secret or not signature:
			return False
		try:
			timestamp, expected = parse(signature)
			date = datetime.fromtimestamp(timestamp, tz=timezone.utc)
			computed = compute(secret, request.get_data(), date)
			return hmac.compare_digest(expected, computed)
		except Exception:
			return False

	def _parse_webhook_event(self, request):
		event = frappe.parse_json(request.get_data(as_text=True))
		obj = (event.get("data") or {}).get("object") or {}
		return event.get("id"), obj.get("order_id") or obj.get("id"), event

	def _map_remote_state(self, decoded) -> SessionStates:
		obj = ((decoded or {}).get("data") or {}).get("object") or {}
		status = obj.get("status")
		if status in PAYMENT_STATUSES["success"]:
			return SessionStates.PAID
		if status in PAYMENT_STATUSES["failure"]:
			return SessionStates.FAILED
		return SessionStates.PROCESSING

	def find_session_log(self, decoded):
		obj = ((decoded or {}).get("data") or {}).get("object") or {}
		order_id = obj.get("order_id")
		if order_id:
			psl = frappe.db.get_value("Payment Session Log", {"correlation_id": order_id})
			if psl:
				return psl
		return super().find_session_log(decoded)

	# ---- reconciler poll ------------------------------------------------
	def _fetch_remote_state(self, psl):
		payment = self.settings.get_processed_payment(psl.gateway_reference) or {}
		status = payment.get("status")
		payload = {"_polled": True, "status": status, "payment_id": payment.get("id")}
		# the poll replaces the stored payload: keep the bank's response code, the only record of why
		# a card payment was refused (the Payments Hub shows it, and a retry depends on it)
		if payment.get("response"):
			payload["response"] = payment["response"]
		if status in PAYMENT_STATUSES["success"]:
			self._flag_duplicate_payments(psl, payment)
			return SessionStates.PAID, payload
		if status in PAYMENT_STATUSES["failure"]:
			return SessionStates.FAILED, payload
		return SessionStates.PROCESSING, payload

	def _capture_gateway_ids(self, psl, payload: dict) -> None:
		"""Record the ``paym_…`` id that took the money: payouts report payments, not intents."""
		payload = payload or {}
		obj = (payload.get("data") or {}).get("object") or {}
		payment_id = payload.get("payment_id") or obj.get("id")
		status = payload.get("status") or obj.get("status")
		if (
			isinstance(payment_id, str)
			and payment_id.startswith("paym_")
			and status in PAYMENT_STATUSES["success"]
			and not psl.gateway_charge_id
		):
			psl.db_set("gateway_charge_id", payment_id)

	def _flag_duplicate_payments(self, psl, booked: dict) -> None:
		"""Raise the other successful payments of the same intent: only one of them gets booked."""
		if not (psl.gateway_reference or "").startswith("pi_"):
			return
		for payment in self.settings.get_intent_payments(psl.gateway_reference):
			if (
				payment.get("id") == booked.get("id")
				or payment.get("status") not in PAYMENT_STATUSES["success"]
			):
				continue
			currency = (payment.get("currency") or psl.currency or "eur").upper()
			PaymentReconciliationIssue.open_unique(
				payment.get("id"),
				"Duplicate Payment",
				_(
					"The customer paid twice: {0} was captured on top of {1}. It is not booked and has to be refunded or allocated."
				).format(payment.get("id"), booked.get("id")),
				payment_gateway=self.gateway,
				payment_session_log=psl.name,
				reference_doctype=psl.reference_doctype,
				reference_docname=psl.reference_docname,
				amount=from_minor_units(payment.get("amount") or 0, currency),
				currency=currency,
			)

	# ---- payouts --------------------------------------------------------
	def sync_payouts(self):
		"""Record every Stancer payout that reached the bank, with what it nets: payments, rejected
		debits, refunds and fees.

		Driven by the scheduled ``ingest_payouts``. A payout is booked only when the gateway has its
		fees-at-payout accounts and the payout adds up; otherwise it stays a draft, which is still the
		record an accountant needs to explain the bank line.
		"""
		from payments.payouts import create_payout_from_data, settlement_accounts_ready

		cutoff = getdate(add_days(nowdate(), -PAYOUT_LOOKBACK_DAYS))
		can_book = settlement_accounts_ready(self.gateway)
		deductions = None

		for remote in self.settings.get_payouts_api().list_all("payouts"):
			payout_id = remote.get("id")
			if not payout_id or remote.get("status") != "paid" or _payout_date(remote) < cutoff:
				continue
			if frappe.db.exists("Payout", {"gateway_payout_id": payout_id}):
				continue
			if deductions is None:
				deductions = self._fetch_deductions()

			frappe.db.savepoint("stancer_payout")
			try:
				data = self._payout_data(remote, deductions)
				payout = frappe.get_doc("Payout", create_payout_from_data(self.gateway, data))
				self._raise_payout_issues(payout, data)
				if can_book and not data["discrepancy"]:
					# on_submit books the clearing entry.
					payout.submit()
			except Exception:
				frappe.db.rollback(save_point="stancer_payout")
				frappe.log_error(
					"Stancer payout ingestion error",
					reference_doctype="Payment Gateway",
					reference_name=self.gateway,
				)

	def sync_disputes(self):
		"""Raise the disputes Stancer has not deducted from a payout yet.

		A rejected direct debit is known days before the payout that takes the money back: this is the
		accountant's notice that a payout to come will be short.
		"""
		cutoff = getdate(add_days(nowdate(), -PAYOUT_LOOKBACK_DAYS))
		for dispute in self.settings.get_disputes_api().list_all("disputes"):
			if dispute.get("payout") or _created_date(dispute) < cutoff:
				continue
			currency = (dispute.get("currency") or "eur").upper()
			self._raise_issue(self._dispute_item(dispute, currency), currency)

	def _fetch_payout(self, gateway_payout_id) -> dict:
		"""Normalise a Stancer payout into the gateway-agnostic dict create_payout_from_data expects."""
		remote = self.settings.get_payouts_api().get_one(gateway_payout_id)
		return self._payout_data(remote, self._fetch_deductions())

	def _fetch_deductions(self) -> dict:
		"""Disputes and refunds by the payout they were deducted from.

		Neither endpoint filters on a payout, and both lists are short.
		"""
		deductions = {}
		for key, api in (
			("disputes", self.settings.get_disputes_api()),
			("refunds", self.settings.get_refunds_api()),
		):
			for row in api.list_all(key):
				if row.get("payout"):
					deductions.setdefault(row.get("payout"), {}).setdefault(key, []).append(row)
		return deductions

	def _payout_data(self, remote: dict, deductions: dict) -> dict:
		payout_id = remote.get("id")
		currency = (remote.get("currency") or "eur").upper()
		payments = self.settings.get_payments_api().list_all("payments", {"payout": payout_id})
		disputes = (deductions.get(payout_id) or {}).get("disputes") or []
		refunds = (deductions.get(payout_id) or {}).get("refunds") or []

		items = [self._payment_item(payment, currency) for payment in payments]
		items += [self._dispute_item(dispute, currency) for dispute in disputes]
		items += [self._refund_item(refund, currency) for refund in refunds]

		fees_minor = int(remote.get("fees") or 0)
		vat_minor = int(remote.get("fees_vat") or 0)
		if fees_minor or vat_minor:
			total = from_minor_units(fees_minor + vat_minor, currency)
			items.append(
				{
					"item_type": "Fees",
					"gateway_reference": payout_id,
					"gross_amount": 0.0,
					"fee_amount": total,
					"tax_amount": from_minor_units(vat_minor, currency),
					"net_amount": -total,
				}
			)

		# Stancer's own identity: amount = payments - disputes - refunds - fees - VAT. A payout that
		# does not honour it carries something the API does not itemise.
		expected_minor = (
			sum(int(p.get("amount") or 0) for p in payments)
			- sum(abs(int(d.get("amount") or 0)) for d in disputes)
			- sum(abs(int(r.get("amount") or 0)) for r in refunds)
			- fees_minor
			- vat_minor
		)
		gap_minor = int(remote.get("amount") or 0) - expected_minor
		if gap_minor:
			gap = from_minor_units(gap_minor, currency)
			items.append(
				{
					"item_type": "Adjustment",
					"gateway_reference": payout_id,
					"gross_amount": gap,
					"net_amount": gap,
					"remarks": _(
						"Amount the payout carries on top of its payments, disputes, refunds and fees."
					),
					"issue": (
						"Payout Discrepancy",
						_(
							"Payout {0} is {1} while its payments, disputes, refunds and fees add up to {2}. Ask Stancer to justify the difference of {3}."
						).format(
							remote.get("reference") or payout_id,
							fmt_money(
								from_minor_units(remote.get("amount") or 0, currency), currency=currency
							),
							fmt_money(from_minor_units(expected_minor, currency), currency=currency),
							fmt_money(gap, currency=currency),
						),
					),
				}
			)

		raw = dict(remote)
		raw["settlement_fees"] = {
			"ht": from_minor_units(fees_minor, currency),
			"vat": from_minor_units(vat_minor, currency),
		}
		return {
			"gateway_payout_id": payout_id,
			"gateway_payout_reference": remote.get("reference"),
			"currency": currency,
			"payout_date": remote.get("date_bank") or _payout_date(remote),
			"declared_net_amount": from_minor_units(remote.get("amount") or 0, currency),
			"discrepancy": bool(gap_minor),
			"items": items,
			"raw": raw,
		}

	def _payment_item(self, payment: dict, currency: str) -> dict:
		amount = from_minor_units(payment.get("amount") or 0, currency)
		item = {
			"item_type": "Payment",
			"gateway_reference": payment.get("id"),
			"order_id": payment.get("order_id"),
			"gross_amount": amount,
			"fee_amount": 0.0,
			"net_amount": amount,
			**self._booking_of(payment),
		}
		if item.get("payment_session_log") or item.get("payment_entry"):
			return item

		# Money Stancer pays out that Dokos never booked. A rejected debit is raised as a dispute.
		if payment.get("status") == "disputed":
			return item
		twin = self._booked_twin(payment)
		if twin:
			item["remarks"] = _("Second payment of an order already paid with {0}").format(twin)
			item["issue"] = (
				"Duplicate Payment",
				_(
					"The customer paid twice: {0} ({1}) was captured for order {2}, already paid with {3}. It is not booked and has to be refunded or allocated."
				).format(
					payment.get("id"), fmt_money(amount, currency=currency), payment.get("order_id"), twin
				),
			)
		else:
			item["remarks"] = _("No payment booked for this gateway payment")
			item["issue"] = (
				"Unbooked Payment",
				_("Stancer paid out {0} ({1}, order {2}) but no payment is booked for it.").format(
					payment.get("id"), fmt_money(amount, currency=currency), payment.get("order_id") or "-"
				),
			)
		return item

	def _dispute_item(self, dispute: dict, currency: str) -> dict:
		amount = from_minor_units(abs(int(dispute.get("amount") or 0)), currency)
		payment_id = dispute.get("payment")
		reason = " ".join(part for part in (dispute.get("type"), dispute.get("response")) if part) or _(
			"no reason given"
		)
		fee = from_minor_units(dispute.get("fee") or 0, currency)
		booking = self._booking_of({"id": payment_id, "order_id": dispute.get("order_id")})
		return {
			"item_type": "Dispute",
			"gateway_reference": dispute.get("id"),
			"order_id": dispute.get("order_id"),
			"gross_amount": -amount,
			"fee_amount": 0.0,
			"net_amount": -amount,
			"remarks": _("{0} on payment {1}").format(reason, payment_id),
			"issue": (
				"Chargeback",
				_(
					"Stancer took back {0} for payment {1} ({2}), plus a fee of {3} excluding VAT. The payment is still booked: cancel or reverse it and collect the invoice again."
				).format(
					fmt_money(amount, currency=currency),
					payment_id,
					reason,
					fmt_money(fee, currency=currency),
				),
			),
			**booking,
		}

	def _refund_item(self, refund: dict, currency: str) -> dict:
		amount = from_minor_units(abs(int(refund.get("amount") or 0)), currency)
		return {
			"item_type": "Refund",
			"gateway_reference": refund.get("id"),
			"gross_amount": -amount,
			"fee_amount": 0.0,
			"net_amount": -amount,
			"remarks": _("Refund of payment {0}").format(refund.get("payment")),
			**self._booking_of({"id": refund.get("payment")}),
		}

	def _booking_of(self, payment: dict) -> dict:
		"""The session and the Payment Entry a Stancer payment was booked through, if any."""
		payment_id = payment.get("id")
		if not payment_id:
			return {}
		psl = frappe.db.get_value(
			"Payment Session Log", {"gateway_charge_id": payment_id}
		) or frappe.db.get_value("Payment Session Log", {"gateway_reference": payment_id})

		if not psl:
			# A session paid before the payment id was recorded: it is known by its intent or by the
			# order id only. Claim it, so that a second payment of the same order cannot.
			candidate = self._session_of_order(payment)
			if candidate and not candidate.gateway_charge_id and candidate.status == SessionStates.PAID.value:
				frappe.db.set_value("Payment Session Log", candidate.name, "gateway_charge_id", payment_id)
				psl = candidate.name

		payment_entry = None
		if psl:
			payment_entry = frappe.db.get_value("Payment Session Log", psl, "payment_entry")
		if not payment_entry:
			payment_entry = frappe.db.get_value("Payment Entry", {"docstatus": 1, "reference_no": payment_id})
		return {"payment_session_log": psl, "payment_entry": payment_entry}

	def _session_of_order(self, payment: dict):
		for filters in (
			{"gateway_reference": payment.get("payment_intent")},
			{"correlation_id": payment.get("order_id")},
		):
			if not next(iter(filters.values())):
				continue
			session = frappe.db.get_value(
				"Payment Session Log", filters, ["name", "gateway_charge_id", "status"], as_dict=True
			)
			if session:
				return session
		return None

	def _booked_twin(self, payment: dict) -> str | None:
		"""The payment already booked for the same order, when this one is a second payment of it."""
		session = self._session_of_order(payment)
		if session and session.gateway_charge_id and session.gateway_charge_id != payment.get("id"):
			return session.gateway_charge_id

		if not payment.get("order_id"):
			return None
		for other in self.settings.get_payments_api().list_all(
			"payments", {"order_id": payment.get("order_id")}
		):
			if other.get("id") == payment.get("id"):
				continue
			if frappe.db.exists("Payment Entry", {"docstatus": 1, "reference_no": other.get("id")}):
				return other.get("id")
		return None

	def _raise_payout_issues(self, payout, data: dict) -> None:
		for item in data["items"]:
			self._raise_issue(item, data["currency"], payout=payout.name)

	def _raise_issue(self, item: dict, currency: str, payout: str | None = None) -> None:
		if not item.get("issue"):
			return
		issue_type, details = item["issue"]
		reference = {}
		if item.get("payment_entry"):
			reference = {"reference_doctype": "Payment Entry", "reference_docname": item["payment_entry"]}
		PaymentReconciliationIssue.open_unique(
			item.get("gateway_reference"),
			issue_type,
			details,
			payment_gateway=self.gateway,
			payment_session_log=item.get("payment_session_log"),
			payout=payout,
			amount=abs(flt(item.get("gross_amount"))),
			currency=currency,
			**reference,
		)


def _payout_date(remote: dict):
	return getdate(remote.get("date_bank")) if remote.get("date_bank") else _created_date(remote, "date")


def _created_date(remote: dict, key: str = "created"):
	timestamp = remote.get(key)
	if not timestamp:
		return getdate(nowdate())
	return datetime.fromtimestamp(int(timestamp), tz=timezone.utc).date()

# Copyright (c) 2026, Dokos SAS and contributors
# For license information, please see license.txt

"""GoCardless payout ingestion, mixed into ``GoCardlessController``.

A GoCardless payout is the list of its *payout items*: payments paid out, fees, and what the payout
takes back (refunds, failed and charged back payments). The items add up to the payout amount.

Each payment item is matched to its Payment Session Log by the GoCardless payment id. A payment that
was paid out without any Payment Entry (its webhook failed) is settled first, through the same
reconciler the poll uses, so the payout finds a Payment Entry to clear instead of landing on the
clearing account as an unexplained line.
"""

from datetime import UTC, datetime
from types import SimpleNamespace

import frappe
from frappe import _
from frappe.utils import flt, fmt_money, getdate

from payments.payment_gateways.doctype.gocardless_settings.api import (
	GoCardlessPayments,
	GoCardlessPayoutItems,
	GoCardlessPayouts,
)
from payments.payouts import (
	_match_psl,
	create_payout_from_data,
	rebook_unbooked_payouts,
	submit_payout,
)
from payments.utils.currency import from_minor_units

_FEE_TYPES = frozenset({"gocardless_fee", "app_fee", "surcharge_fee"})
_REFUND_TYPES = frozenset({"payment_refunded", "refund"})
_REVERSAL_TYPES = frozenset({"payment_failed", "payment_charged_back"})


class GoCardlessPayoutSync:
	def _fetch_payout(self, gateway_payout_id) -> dict:
		"""Normalise a GoCardless payout into the gateway-agnostic dict create_payout_from_data expects.

		The items must add up to the amount GoCardless wired: when they do not, the payout carries an
		adjustment line for the gap and is flagged as a discrepancy.
		"""
		payout = GoCardlessPayouts(self.settings).get(gateway_payout_id)
		records = list(GoCardlessPayoutItems(self.settings).list_all(gateway_payout_id))
		return self._payout_data(payout, records)

	def sync_payouts(self):
		"""Ingest the GoCardless payouts that have been paid, and book each one exactly once.

		Driven by the scheduled ``ingest_payouts``. A payout already booked is skipped, and one whose
		booking failed stays a draft and is booked again on the next run.

		Only payouts created since the gateway's first payment session are taken: older ones settle
		payments booked before the payment sessions, without a clearing account, and booking them
		again would debit the bank a second time.
		"""
		rebook_unbooked_payouts(self.gateway)

		since = self._payout_floor()
		if not since:
			return

		created_after = datetime.fromtimestamp(since, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")
		remote_payouts = GoCardlessPayouts(self.settings).list_all(
			status="paid", **{"created_at[gte]": created_after}
		)
		for remote in remote_payouts:
			gateway_payout_id = remote.id
			if frappe.db.exists("Payout", {"gateway_payout_id": gateway_payout_id, "docstatus": ("!=", 0)}):
				continue
			try:
				self._ingest_payout(remote)
			except Exception:
				frappe.log_error(
					_("GoCardless payout {0} could not be ingested").format(gateway_payout_id),
					reference_doctype="Payment Gateway",
					reference_name=self.gateway,
				)

	def _ingest_payout(self, remote) -> None:
		records = list(GoCardlessPayoutItems(self.settings).list_all(remote.id))
		data = self._payout_data(remote, records)
		# Settling can commit, so it happens before the savepoint that protects the booking.
		for item in data["items"]:
			if item["item_type"] == "Payment":
				item["payment_entry"] = self._settle_missing_payment_entry(item["gateway_reference"])

		frappe.db.savepoint("gocardless_payout")
		try:
			payout = frappe.get_doc("Payout", create_payout_from_data(self.gateway, data))
			self._raise_payout_issues(payout, data)
			if payout.docstatus != 0 or payout.status == "Discrepancy":
				return
			# on_submit already books the clearing entry: booking here too would double it.
			submit_payout(payout)
		except Exception:
			frappe.db.rollback(save_point="gocardless_payout")
			raise

	# ---- payout data ---------------------------------------------------
	def _payout_data(self, payout, records: list) -> dict:
		currency = (payout.currency or "").upper()
		items = [self._payout_item(record, currency) for record in records]
		items = [item for item in items if item]

		declared_minor = int(payout.amount or 0)
		net_minor = sum(int(record.amount or 0) for record in records)
		gap_minor = declared_minor - net_minor
		if gap_minor:
			items.append(self._gap_item(payout.id, currency, declared_minor, net_minor))

		return {
			"gateway_payout_id": payout.id,
			"gateway_payout_reference": getattr(payout, "reference", None),
			"currency": currency,
			"payout_date": self._arrival_date(payout),
			"gross_amount": sum(flt(item["gross_amount"]) for item in items),
			"total_fees": sum(flt(item["fee_amount"]) for item in items),
			"net_amount": sum(flt(item["net_amount"]) for item in items),
			"declared_net_amount": from_minor_units(declared_minor, currency),
			"discrepancy": bool(gap_minor),
			"items": items,
			"raw": {"id": payout.id, "amount": declared_minor, "currency": currency},
		}

	def _payout_item(self, record, currency: str) -> dict:
		"""One payout item for a GoCardless payout item. Amounts are signed as GoCardless signs them."""
		kind = record.type
		links = getattr(record, "links", None) or SimpleNamespace()
		payment_id = getattr(links, "payment", None)
		amount = from_minor_units(int(record.amount or 0), currency)
		item = {"gateway_reference": payment_id or getattr(links, "refund", None) or kind}

		if kind == "payment_paid_out":
			item.update(item_type="Payment", gross_amount=amount, fee_amount=0.0, net_amount=amount)
		elif kind in _FEE_TYPES:
			# Fees are their own items: no gross, the whole amount is a fee, VAT included.
			vat = abs(sum(from_minor_units(int(t.get("amount") or 0), currency) for t in self._taxes(record)))
			item.update(
				item_type="Fees",
				gross_amount=0.0,
				fee_amount=-amount,
				tax_amount=vat,
				net_amount=amount,
				remarks=_("GoCardless fee on payment {0}").format(payment_id) if payment_id else None,
			)
		elif kind in _REFUND_TYPES:
			item.update(
				item_type="Refund",
				gross_amount=amount,
				fee_amount=0.0,
				net_amount=amount,
				remarks=_("Refund of payment {0}").format(payment_id),
			)
		elif kind in _REVERSAL_TYPES:
			item.update(self._reversal_item(kind, payment_id, amount, currency))
		else:
			item.update(
				item_type="Adjustment",
				gross_amount=amount,
				fee_amount=0.0,
				net_amount=amount,
				remarks=kind,
			)

		item["payment_session_log"] = self._payment_session_of(payment_id)
		return item

	def _reversal_item(self, kind: str, payment_id: str, amount: float, currency: str) -> dict:
		"""A payment taken back after it was paid out: a failed debit or a chargeback."""
		return {
			"item_type": "Dispute",
			"gross_amount": amount,
			"fee_amount": 0.0,
			"net_amount": amount,
			"remarks": _("{0} on payment {1}").format(kind.replace("_", " "), payment_id),
			"issue": (
				"Chargeback",
				_(
					"GoCardless took back {0} for payment {1}. The payment is still booked: cancel or reverse it and collect the invoice again."
				).format(fmt_money(-amount, currency=currency), payment_id),
			),
		}

	def _gap_item(self, payout_id: str, currency: str, declared_minor: int, net_minor: int) -> dict:
		gap = from_minor_units(declared_minor - net_minor, currency)
		return {
			"item_type": "Adjustment",
			"gateway_reference": payout_id,
			"gross_amount": gap,
			"fee_amount": 0.0,
			"net_amount": gap,
			"remarks": _("Amount the payout carries on top of its payout items."),
			"issue": (
				"Payout Discrepancy",
				_(
					"GoCardless payout {0} is {1} while its payout items add up to {2}. Check the difference of {3} in the GoCardless dashboard."
				).format(
					payout_id,
					fmt_money(from_minor_units(declared_minor, currency), currency=currency),
					fmt_money(from_minor_units(net_minor, currency), currency=currency),
					fmt_money(gap, currency=currency),
				),
			),
		}

	@staticmethod
	def _taxes(record) -> list[dict]:
		return [t if isinstance(t, dict) else vars(t) for t in (getattr(record, "taxes", None) or [])]

	@staticmethod
	def _arrival_date(payout):
		arrival = getattr(payout, "arrival_date", None) or getattr(payout, "created_at", None)
		return getdate(arrival[:10]) if arrival else None

	@staticmethod
	def _payment_session_of(payment_id):
		return _match_psl(payment_id)

	# ---- payments paid out without a Payment Entry ---------------------
	def _settle_missing_payment_entry(self, payment_id: str) -> str | None:
		"""Book the Payment Entry a failed payment webhook missed. Returns its name, or None.

		The payment is paid out, so GoCardless has the money. An existing Payment Entry, reconciled or
		cancelled included, is left alone: nothing is created twice.
		"""
		if not payment_id or frappe.db.exists("Payment Entry", {"reference_no": payment_id}):
			return None

		session = self._payment_session_of(payment_id)
		if session and frappe.db.get_value("Payment Session Log", session, "payment_entry"):
			return None

		frappe.db.savepoint("gocardless_missing_payment_entry")
		try:
			if session:
				self.reconcile(frappe.get_doc("Payment Session Log", session), source="payout")
			else:
				self._settle_from_metadata(payment_id)
		except Exception:
			frappe.log_error(
				_("GoCardless payout: the payment entry of payment {0} could not be created").format(
					payment_id
				),
				reference_doctype="Payment Gateway",
				reference_name=self.gateway,
			)
			self._rollback_settlement()
		return frappe.db.get_value("Payment Entry", {"reference_no": payment_id, "docstatus": 1})

	@staticmethod
	def _rollback_settlement() -> None:
		try:
			frappe.db.rollback(save_point="gocardless_missing_payment_entry")
		except Exception:
			# The booking committed before it failed, which released the savepoint: nothing to undo.
			pass

	def _settle_from_metadata(self, payment_id: str) -> None:
		"""A payment with no session (taken by the v1 flow): its metadata names the document it pays."""
		metadata = getattr(GoCardlessPayments(self.settings).get(payment_id), "metadata", None) or {}
		doctype = metadata.get("reference_doctype")
		name = metadata.get("reference_docname") or metadata.get("reference_name")
		if metadata.get("payment_request"):  # Older payments only carry the payment request
			doctype, name = "Payment Request", metadata["payment_request"]
		if doctype and name and frappe.db.exists(doctype, name):
			frappe.get_doc(doctype, name).run_method(
				"on_payment_authorized", status="Paid", reference_no=payment_id
			)

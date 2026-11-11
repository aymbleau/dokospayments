# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

"""Fees at payout (objective 4).

Payment Entries are booked at *gross* into a per-Mode-of-Payment-Account clearing account. When the
gateway later settles a batch of payments to the bank, a Payout is ingested and a single Journal
Entry clears the clearing account to Bank + Fees + VAT (+ FX):

    Dr Bank                 net
    Dr Gateway Fees         fee (ex-VAT)
    Dr Input VAT            tax
        Cr Clearing Account gross

The clearing account nets to zero; any residual is a visible signal of drift. Submitted Payment
Entries are never mutated, so fees are always correct (real payout numbers, not a callback estimate)
and there is no destructive cancel-and-rebook.
"""

import frappe
from frappe import _
from frappe.utils import flt, nowdate


def book_payout_journal_entry(payout):
	"""Create and submit the Journal Entry that clears a payout's clearing account to Bank/Fees/VAT.

	Returns the submitted Journal Entry, or None when there is nothing bookable.
	"""
	company = payout.company
	entries = {}  # (account, cost_center) -> {"debit": x, "credit": y}

	def add(account, cost_center, debit=0.0, credit=0.0):
		if not account:
			return
		key = (account, cost_center or None)
		row = entries.setdefault(key, {"debit": 0.0, "credit": 0.0})
		row["debit"] += flt(debit)
		row["credit"] += flt(credit)

	settlement_fees = _settlement_fees(payout)

	precision = _amount_precision()
	for item in payout.items:
		defaults = _mode_defaults(item, company, payout.payment_gateway)
		booked_account = _booked_account(item, company, defaults.get("clearing_account"))
		if booked_account:
			# The payment was booked on another account than the clearing account (the bank, when the
			# mode had no clearing account yet): take it back from there, or the bank gets it twice.
			add(booked_account, None, credit=flt(item.gross_amount))
		else:
			add(defaults.get("clearing_account"), defaults.get("cost_center"), credit=flt(item.gross_amount))

		if settlement_fees is None:
			# No settlement file (e.g. Stripe/PayPal): split each item's fee via the configured tax rate.
			fee_ex_vat, tax = split_fee(item.fee_amount, defaults.get("fee_tax_rate"), precision)
			add(defaults.get("fee_account"), defaults.get("cost_center"), debit=fee_ex_vat)
			add(defaults.get("tax_account"), defaults.get("cost_center"), debit=tax)

	if settlement_fees is not None:
		# JRFI payouts: book the fee HT + VAT straight from the settlement file's FIN block (the source
		# of truth, already validated to reconcile with the lines) — never a local rate.
		fee_accounts = _settlement_fee_accounts(payout, company)
		ht = flt(settlement_fees.get("ht"))
		vat = flt(settlement_fees.get("vat"))
		if ht:
			add(fee_accounts.get("fee_account"), fee_accounts.get("cost_center"), debit=ht)
		if vat:
			add(fee_accounts.get("tax_account"), fee_accounts.get("cost_center"), debit=vat)

	# Debit the bank with the net amount that actually landed.
	add(_bank_gl_account(payout), None, debit=flt(payout.net_amount))

	# Balancing FX line (settlement vs. transaction currency), if any.
	if flt(payout.fx_adjustment):
		add(
			_fx_account(company),
			None,
			debit=max(0.0, -flt(payout.fx_adjustment)),
			credit=max(0.0, flt(payout.fx_adjustment)),
		)

	if not entries:
		return None

	journal_entry = frappe.new_doc("Journal Entry")
	journal_entry.voucher_type = "Journal Entry"
	journal_entry.company = company
	journal_entry.posting_date = payout.payout_date or nowdate()
	journal_entry.cheque_no = payout.gateway_payout_id
	journal_entry.cheque_date = payout.payout_date or nowdate()
	journal_entry.user_remark = _("Gateway payout {0}").format(payout.gateway_payout_id)

	for (account, cost_center), amounts in entries.items():
		debit, credit = _positive_sides(amounts["debit"], amounts["credit"])
		if not debit and not credit:
			continue
		row = {
			"account": account,
			"debit_in_account_currency": debit,
			"credit_in_account_currency": credit,
		}
		if cost_center:
			row["cost_center"] = cost_center
		journal_entry.append("accounts", row)

	journal_entry.insert(ignore_permissions=True)
	journal_entry.submit()
	return journal_entry


def split_fee(fee, fee_tax_rate, precision=2):
	"""Split a VAT-inclusive fee into ``(fee ex-VAT, VAT)``, both rounded to ``precision``.

	The VAT is rounded first and the ex-VAT part is what is left, so the two always add up to the fee.
	Rounding both halves on their own can move the total by 0.01 (1.23 at 20% gives 1.025 + 0.205),
	and the Journal Entry then refuses to balance.
	"""
	fee = flt(fee, precision)
	rate = flt(fee_tax_rate) / 100.0
	tax = flt(fee - fee / (1 + rate), precision) if rate else 0.0
	return flt(fee - tax, precision), tax


def _amount_precision():
	return frappe.get_precision("Journal Entry Account", "debit_in_account_currency") or 2


def _booked_account(item, company, clearing_account):
	"""The account a payout item's Payment Entry was booked on, when it is not the clearing account.

	Payments are booked on the clearing account of their mode, but only when the mode has one: a
	payment taken before it was configured was booked straight on the mode's default account. A refund
	is booked from the mode's default account as well. The payout must clear the account the entry
	actually used. Returns None when the item books on the clearing account as usual.
	"""
	item_type = item.get("item_type") or "Payment"
	if not item.payment_entry or item_type not in ("Payment", "Refund"):
		return None
	entry = frappe.db.get_value(
		"Payment Entry",
		item.payment_entry,
		["payment_type", "paid_to", "paid_from", "company", "docstatus"],
		as_dict=True,
	)
	if not entry or entry.docstatus != 1 or entry.company != company:
		return None
	expected_type = "Receive" if item_type == "Payment" else "Pay"
	if entry.payment_type != expected_type:
		return None
	account = entry.paid_to if expected_type == "Receive" else entry.paid_from
	return account if account and account != clearing_account else None


def _positive_sides(debit, credit):
	"""Net an account's debit and credit into one positive side of the entry.

	A payout is not always money coming in: rejected direct debits and refunds are netted in it, so the
	clearing credit, or the bank debit itself when the gateway takes money back, can come out negative.
	An account can also be on both sides: the bank receives the payout and gives back a payment that
	was booked on it directly.
	"""
	balance = flt(debit) - flt(credit)
	return (balance, 0.0) if balance > 0 else (0.0, -balance)


def create_payout_from_data(gateway, data):
	"""Build a draft Payout from a gateway-agnostic payout dict (see StripeController._fetch_payout).

	Idempotent on ``gateway_payout_id``. Matches each item back to its Payment Session Log by the
	gateway reference so the booking can resolve per-mode accounts.
	"""
	existing = frappe.db.get_value("Payout", {"gateway_payout_id": data["gateway_payout_id"]})
	if existing:
		return existing

	company = _gateway_company(gateway)
	payout = frappe.new_doc("Payout")
	payout.payment_gateway = gateway
	payout.gateway_payout_id = data["gateway_payout_id"]
	payout.payout_date = data.get("payout_date") or nowdate()
	payout.currency = data.get("currency")
	payout.company = company
	payout.bank_account = _gateway_bank_account(gateway)
	payout.fx_adjustment = flt(data.get("fx_adjustment"))
	payout.raw_payload = frappe.as_json(data.get("raw") or {})
	payout.gateway_payout_reference = data.get("gateway_payout_reference")
	payout.declared_net_amount = data.get("declared_net_amount")
	if data.get("discrepancy"):
		payout.status = "Discrepancy"

	for item in data.get("items", []):
		psl = item.get("payment_session_log") or _match_psl(item.get("gateway_reference"))
		payment_entry = item.get("payment_entry")
		if not payment_entry and psl:
			payment_entry = frappe.db.get_value("Payment Session Log", psl, "payment_entry")
		if not payment_entry:
			payment_entry = _match_payment_entry(item.get("gateway_reference"))
		payout.append(
			"items",
			{
				"item_type": item.get("item_type") or "Payment",
				"order_id": item.get("order_id"),
				"remarks": item.get("remarks"),
				"payment_session_log": psl,
				"payment_entry": payment_entry,
				"mode_of_payment": frappe.db.get_value("Payment Session Log", psl, "mode_of_payment")
				if psl
				else None,
				"gateway_reference": item.get("gateway_reference"),
				"gross_amount": item.get("gross_amount"),
				"fee_amount": item.get("fee_amount"),
				"tax_amount": item.get("tax_amount"),
				"net_amount": item.get("net_amount"),
			},
		)

	payout.insert(ignore_permissions=True)
	return payout.name


def submit_payout(payout) -> bool:
	"""Submit a draft payout, which books it. On failure, leave it a draft for the next run.

	Without the savepoint, a failed Journal Entry leaves the payout submitted with nothing booked, and
	no later run looks at it again. Returns True when the payout was booked.
	"""
	frappe.db.savepoint("payout_booking")
	try:
		payout.submit()
	except Exception:
		frappe.db.rollback(save_point="payout_booking")
		frappe.log_error("Payout booking error", reference_doctype="Payout", reference_name=payout.name)
		return False
	return True


def rebook_unbooked_payouts(gateway):
	"""Book the payouts that were submitted while their Journal Entry failed.

	Before ``submit_payout``, such a payout stayed submitted, in the Draft status, with no Journal Entry.
	"""
	for name in frappe.get_all(
		"Payout",
		filters={
			"payment_gateway": gateway,
			"docstatus": 1,
			"status": "Draft",
			"journal_entry": ("is", "not set"),
		},
		pluck="name",
	):
		frappe.db.savepoint("payout_booking")
		try:
			frappe.get_doc("Payout", name).book()
		except Exception:
			frappe.db.rollback(save_point="payout_booking")
			frappe.log_error("Payout booking error", reference_doctype="Payout", reference_name=name)


def _gateway_company(gateway):
	account = frappe.db.get_value("Payment Gateway Account", {"payment_gateway": gateway}, "company")
	return account or frappe.defaults.get_global_default("company")


def _gateway_mode_account(gateway, fields):
	"""The Mode of Payment Account row this gateway's payouts book against.

	Scoped to the company ``create_payout_from_data`` stamps on the Payout, because that is the company
	``_mode_defaults`` resolves the accounts against when the Journal Entry is built. Gateway alone is
	not enough: a Mode of Payment carries one row per company, so an unrelated company's row would
	otherwise answer for this one.
	"""
	return frappe.db.get_value(
		"Mode of Payment Account",
		{"payment_gateway": gateway, "company": _gateway_company(gateway)},
		fields,
		as_dict=True,
	)


def _gateway_bank_account(gateway):
	accounts = _gateway_mode_account(gateway, ["default_account"])
	if accounts and accounts.default_account:
		return frappe.db.get_value("Bank Account", {"account": accounts.default_account})
	return None


def settlement_accounts_ready(gateway) -> bool:
	"""Whether a settlement file for ``gateway`` has anywhere to book.

	``book_payout_journal_entry`` posts nothing without the gateway's Mode of Payment Account, and the
	payout is then stamped Booked with no Journal Entry behind it. A settlement pull checks this once
	per sweep and holds off, so files queue instead of failing one by one.

	Coarse on purpose: it answers "has anyone configured fees-at-payout for this gateway", not "will
	this particular wire balance". ``_assert_payout_booked`` stays the per-file check, and its message
	names the pieces this one does not look at — the cost center, the gateway Bank Account, and the tax
	account, which a settlement only needs when its fees actually carry VAT. Being wrong the other way
	is worse: a gate that pauses a merchant who could have booked lets the files expire unnoticed.
	"""
	accounts = _gateway_mode_account(gateway, ["default_account", "clearing_account", "fee_account"])
	return bool(accounts) and all(accounts.values())


def _match_psl(gateway_reference):
	"""Find the session a payout item belongs to.

	A payout item is keyed on whatever id the gateway settles against, which is not always the id it
	handed out at checkout — Stripe reports payouts against the charge (``ch_…``) while the session
	holds the Checkout Session (``cs_…``). So match on either.
	"""
	if not gateway_reference:
		return None
	return frappe.db.get_value(
		"Payment Session Log", {"gateway_reference": gateway_reference}
	) or frappe.db.get_value("Payment Session Log", {"gateway_charge_id": gateway_reference})


def _match_payment_entry(gateway_reference):
	"""Find a Payment Entry booked straight against the gateway's payment id.

	Entries booked before the session model have no Payment Session Log to go through; their
	``reference_no`` is the id the payout reports.
	"""
	if not gateway_reference:
		return None
	return frappe.db.get_value("Payment Entry", {"docstatus": 1, "reference_no": gateway_reference})


def _mode_defaults(item, company, gateway=None):
	"""The accounts a payout item books against, by its own mode or else by the gateway's.

	A settlement wire carries lines that are not payments — adjustments, holdbacks, litigation — and
	lines whose session predates the gateway or was purged. They match no Payment Session Log, so they
	resolve no Mode of Payment. Dropping them would leave their gross out of the credit side while the
	bank debit still carries the whole wire, and the Journal Entry would refuse to balance.

	Their gross lands on the gateway's own clearing account instead, where it stays visible: nothing
	debited it, so the account no longer nets to zero.
	"""
	mode = item.mode_of_payment
	if not mode and item.payment_session_log:
		mode = frappe.db.get_value("Payment Session Log", item.payment_session_log, "mode_of_payment")

	if mode:
		filters = {"parent": mode, "company": company}
	elif gateway:
		filters = {"payment_gateway": gateway, "company": company}
	else:
		return {}

	return (
		frappe.db.get_value(
			"Mode of Payment Account",
			filters,
			["clearing_account", "fee_account", "tax_account", "fee_tax_rate", "cost_center"],
			as_dict=True,
		)
		or {}
	)


def _settlement_fees(payout):
	"""Fee HT/VAT carried from a settlement file (JRFI), or None for gateways that book fees per item."""
	raw = frappe.parse_json(payout.raw_payload or "{}")
	return raw.get("settlement_fees") if isinstance(raw, dict) else None


def _settlement_fee_accounts(payout, company):
	"""The Mode of Payment Account whose fee/VAT/cost-center the file-level fees post to.

	A settlement file is one wire for one gateway, so its items share a single mode; the first item that
	resolves fee accounts carries them for the whole payout.
	"""
	for item in payout.items:
		defaults = _mode_defaults(item, company, payout.payment_gateway)
		if defaults.get("fee_account") or defaults.get("tax_account"):
			return defaults
	return {}


def fee_tax_totals(payout, company):
	"""Return ``(fee ex-VAT, VAT)`` for the whole payout — the same split the Journal Entry books.

	From the settlement file's FIN block when present (JRFI, the source of truth), otherwise the
	per-item fee split via each mode's configured tax rate. Keeps ``Payout.total_fees`` / ``total_tax``
	in step with the booked ``Dr Gateway Fees`` / ``Dr Input VAT`` lines.
	"""
	settlement = _settlement_fees(payout)
	if settlement is not None:
		return flt(settlement.get("ht")), flt(settlement.get("vat"))

	fee_ex_vat = tax = 0.0
	precision = _amount_precision()
	for item in payout.items:
		rate = _mode_defaults(item, company, payout.payment_gateway).get("fee_tax_rate")
		item_fee, item_tax = split_fee(item.fee_amount, rate, precision)
		tax += item_tax
		fee_ex_vat += item_fee
	return fee_ex_vat, tax


def _bank_gl_account(payout):
	if payout.bank_account:
		return frappe.db.get_value("Bank Account", payout.bank_account, "account")
	return None


def _fx_account(company):
	return frappe.get_cached_value("Company", company, "exchange_gain_loss_account")


def ingest_payouts():
	"""Scheduled: pull new payouts from each v2 gateway that supports payout ingestion.

	Gateway-agnostic entry point; the concrete payout listing is gateway-specific (a controller that
	implements ``sync_payouts``). No-op for gateways that do not.
	"""
	from payments.controllers import PaymentController

	mapping = frappe.get_hooks("payment_v2_controllers") or {}
	gateways = frappe.get_all(
		"Payment Gateway",
		filters={"disabled": 0, "gateway_settings": ("in", list(mapping.keys()))},
		pluck="name",
	)
	for gateway in gateways:
		try:
			controller = PaymentController.for_gateway(gateway)
			if hasattr(controller, "sync_payouts"):
				controller.sync_payouts()
			if hasattr(controller, "sync_disputes"):
				controller.sync_disputes()
		except Exception:
			frappe.log_error(
				"Payout ingestion error", reference_doctype="Payment Gateway", reference_name=gateway
			)

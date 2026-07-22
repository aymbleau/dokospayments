# Copyright (c) 2026, Dokos SAS and contributors
# For license information, please see license.txt

"""Parser for Lyra JRFI settlement journals (payout reconciliation).

A JRFI file (*Journal de réconciliation financière*) is one bank wire = one Dokos ``Payout``. It is a
``;``-separated text file made of three block types, each introduced by a literal column-name header
row whose first cell is ``RECORD_CODE`` (there is no ``ENTETE`` marker):

    RECORD_CODE;…(TITRE columns)     TITRE  -> the wire / payout       (exactly one)
    RECORD_CODE;…(DETAIL columns)    DETAIL -> payout items            (1..n)
    RECORD_CODE;…(FIN columns)       FIN    -> totals                  (exactly one)

``parse_jrfi`` returns the gateway-agnostic payout dict that ``payments.payouts.create_payout_from_data``
consumes (the same shape ``StripeController._fetch_payout`` produces). Amounts are converted to major
currency units, because that is what ``create_payout_from_data`` / ``Payout.compute_totals`` expect.
"""

from __future__ import annotations

import csv
import io
from decimal import Decimal

from payments.payment_gateways.doctype.lyra_settings.lyra_settings import (
	currency_exponent,
	from_minor_units,
)

# --- block markers ---------------------------------------------------------------------------------
_HEADER = "RECORD_CODE"
_TITRE = "TITRE"
_DETAIL = "DETAIL"
_FIN = "FIN"

# Every wire's items net to zero against the wire total in real data; synthetic samples do not. A
# discrepancy beyond this many major units is flagged (never raised). 0.01 = one cent.
_WIRE_TOLERANCE = Decimal("0.01")

_TYPE_OPERATION_MAP = {
	"DEBIT": "DEBIT",
	"REFUND": "REFUND",
	"CHARGEBACK": "CHARGEBACK",
}


def charge_to_decimal(value: str, currency: str) -> Decimal | None:
	"""Fractional-cent charge field -> exact major-unit ``Decimal`` (``0.235`` cents -> ``0.00235`` EUR).

	Uses ``Decimal`` so sub-cent scheme/bank charges never pick up binary-float noise. Empty stays
	``None`` (the field is genuinely absent, not zero, on many lines).
	"""
	text = (value or "").strip()
	if text == "":
		return None
	return Decimal(text) / (Decimal(10) ** currency_exponent(currency))


def _int_minor(value: str) -> int:
	"""Integer minor-unit cell -> int; empty -> 0. Used for BRUT/NET/COMMISSION (never fractional)."""
	text = (value or "").strip()
	return int(text) if text else 0


def _clean(value: str | None) -> str | None:
	"""Trim and turn empty strings into ``None`` so absent ids read as ``None``, not ``''``."""
	text = (value or "").strip()
	return text or None


def _normalize_type(raw: str | None) -> str:
	return _TYPE_OPERATION_MAP.get((raw or "").strip().upper(), "OTHER")


def _build_item(detail: dict, currency: str) -> dict:
	"""One DETAIL row -> one normalized Payout Item dict.

	``fee_amount`` is the VAT-inclusive per-line fee (BRUT - NET when NET is present, else the HT
	COMMISSION_AMOUNT) — the same convention ``book_payout_journal_entry`` books from, splitting VAT
	back out via the Mode of Payment Account ``fee_tax_rate``.
	"""
	brut_minor = _int_minor(detail.get("BRUT_AMOUNT"))
	net_raw = (detail.get("NET_AMOUNT") or "").strip()

	if net_raw:
		net_minor = int(net_raw)
		fee_minor = brut_minor - net_minor
	else:
		# NET absent: fall back to the HT commission and derive the net from it.
		commission_minor = _int_minor(detail.get("COMMISSION_AMOUNT"))
		fee_minor = commission_minor
		net_minor = brut_minor - commission_minor

	return {
		# --- keys create_payout_from_data / Payout Item consume ---
		"gateway_reference": _clean(detail.get("ORDER_ID")),
		"gross_amount": from_minor_units(brut_minor, currency),
		"fee_amount": from_minor_units(fee_minor, currency),
		"tax_amount": None,  # JRFI has no per-line VAT; the booking derives it from fee_tax_rate
		"net_amount": from_minor_units(net_minor, currency),
		# --- extra context for the sync_payouts glue (ignored by create_payout_from_data) ---
		"gateway_charge_id": _clean(detail.get("TRANSACTION_UUID")),
		"original_transaction_uuid": _clean(detail.get("ORIGINAL_TRANSACTION_UUID")),
		"type_operation": _normalize_type(detail.get("TYPE_OPERATION")),
		"type_operation_raw": _clean(detail.get("TYPE_OPERATION")),
		"charges": {
			"commission": charge_to_decimal(detail.get("COMMISSION_AMOUNT"), currency),
			"interchange": charge_to_decimal(detail.get("INTERCHANGE_CHARGE_AMOUNT"), currency),
			"scheme": charge_to_decimal(detail.get("SCHEME_CHARGE_AMOUNT"), currency),
			"bank": charge_to_decimal(detail.get("BANK_CHARGE_AMOUNT"), currency),
		},
	}


def _parse_fin(fin: dict, currency: str) -> dict:
	"""FIN totals row -> major-unit dict (kept for reconciliation/warnings, not booked)."""
	amount_fields = (
		"SALES_AMOUNT",
		"CHARGEBACK_AMOUNT",
		"REFUND_AMOUNT",
		"FEES_TTC_AMOUNT",
		"FEES_HT_AMOUNT",
		"FEES_VAT_AMOUNT",
		"LITIGATION_AMOUNT",
		"HOLDBACK_AMOUNT",
		"MISC_OPERATIONS_AMOUNT",
		"MKP_OPERATOR_SALES_AMOUNT",
		"MKP_OPERATOR_FEE_AMOUNT",
	)
	totals = {name.lower(): from_minor_units(_int_minor(fin.get(name)), currency) for name in amount_fields}
	totals["lines_number"] = _int_minor(fin.get("LINES_NUMBER"))
	return totals


def parse_jrfi(text: str) -> dict:
	"""Parse a JRFI settlement journal into the normalized payout dict create_payout_from_data expects.

	Columns are resolved BY NAME against the active ``RECORD_CODE`` header, never by position (the three
	blocks have 10 / 58 / 13 columns). Raises ``ValueError`` only on a structurally broken file (no TITRE
	block); the wire-total invariant is reported via ``discrepancy`` / ``warnings``, never raised, because
	official samples are synthetic and real payouts can legitimately drift.
	"""
	reader = csv.reader(io.StringIO(text), delimiter=";")

	header: list[str] | None = None
	titre: dict | None = None
	details: list[dict] = []
	fin: dict | None = None

	for row in reader:
		if not row or all(cell == "" for cell in row):
			continue
		code = row[0]
		if code == _HEADER:
			header = row
			continue
		if header is None:
			raise ValueError(f"JRFI data row before any RECORD_CODE header: {row[:2]}")
		# strict=False on purpose: a row may carry fewer/more trailing cells than its header (absent
		# trailing fields are simply omitted); missing columns then read as empty, never raise.
		record = dict(zip(header, row, strict=False))
		if code == _TITRE:
			titre = record
		elif code == _DETAIL:
			details.append(record)
		elif code == _FIN:
			fin = record
		# Unknown record codes are ignored on purpose (forward-compatible with new block types).

	if titre is None:
		raise ValueError("JRFI file has no TITRE (wire) block")

	currency = (titre.get("CURRENCY") or "").upper()
	items = [_build_item(d, currency) for d in details]

	wire_amount = from_minor_units(_int_minor(titre.get("WIRE_AMOUNT")), currency)
	items_net_total = sum((Decimal(str(i["net_amount"])) for i in items), Decimal("0"))

	warnings: list[str] = []
	discrepancy = (items_net_total - Decimal(str(wire_amount))).copy_abs() > _WIRE_TOLERANCE
	if discrepancy:
		warnings.append(
			f"Wire total {wire_amount} {currency} does not match sum of item net {items_net_total} "
			f"{currency} (delta {items_net_total - Decimal(str(wire_amount))})"
		)
	if fin is not None and fin.get("LINES_NUMBER") and _int_minor(fin.get("LINES_NUMBER")) != len(items):
		warnings.append(
			f"FIN.LINES_NUMBER {fin.get('LINES_NUMBER')} does not match parsed item count {len(items)}"
		)

	return {
		# --- consumed by create_payout_from_data ---
		"gateway_payout_id": _clean(titre.get("WIRE_REFERENCE")),
		"payout_date": _clean(titre.get("WIRE_EXECUTION_DATE")),
		"currency": currency,
		"items": items,
		"raw": {"titre": titre, "fin": fin, "detail_count": len(details)},
		# --- extra context for the sync_payouts glue ---
		"wire_amount": wire_amount,
		"wire_iban": _clean(titre.get("WIRE_IBAN")),
		"fin": _parse_fin(fin, currency) if fin is not None else None,
		"discrepancy": discrepancy,
		"warnings": warnings,
	}

# Copyright (c) 2026, Dokos SAS and contributors
# For license information, please see license.txt

"""Minor-unit conversion for gateway APIs, which quote amounts in the currency's smallest unit.

A hardcoded factor of 100 only holds for two-decimal currencies: it over-charges a zero-decimal one
(JPY, KRW…) a hundredfold and under-charges a three-decimal one (KWD, BHD…) tenfold. Every gateway
adapter converts through here instead.

The exponents are ISO 4217, not CLDR: ``babel.numbers.get_currency_precision`` reports IQD as
zero-decimal because fils are no longer used in practice, while gateways still bill it in fils.
"""

from frappe.utils import flt

# ISO 4217 currencies whose minor unit is not the usual 1/100. Everything else is exponent 2.
_ZERO_DECIMAL_CURRENCIES = frozenset(
	{
		"BIF",
		"CLP",
		"DJF",
		"GNF",
		"ISK",
		"JPY",
		"KMF",
		"KRW",
		"PYG",
		"RWF",
		"UGX",
		"VND",
		"VUV",
		"XAF",
		"XOF",
		"XPF",
	}
)
_THREE_DECIMAL_CURRENCIES = frozenset({"BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"})


def currency_exponent(currency: str) -> int:
	"""Number of decimal places in ``currency``'s smallest unit (2 for EUR/USD, 0 for JPY, 3 for KWD)."""
	code = (currency or "").upper()
	if code in _ZERO_DECIMAL_CURRENCIES:
		return 0
	if code in _THREE_DECIMAL_CURRENCIES:
		return 3
	return 2


def to_minor_units(amount, currency: str) -> int:
	"""Convert a decimal amount to integer minor units (EUR 50.00 → 5000, JPY 500 → 500)."""
	factor = 10 ** currency_exponent(currency)
	return int(round(flt(amount) * factor))


def from_minor_units(value, currency: str) -> float:
	"""Inverse of :func:`to_minor_units`."""
	factor = 10 ** currency_exponent(currency)
	return flt(value) / factor

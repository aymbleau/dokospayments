# Copyright (c) 2026, Dokos SAS and contributors
# For license information, please see license.txt

"""Lyra (REST API V4 / "krypton") gateway settings.

Lyra is the PSP behind the krypton platform shared with PayZen and Systempay, so the same integration
serves all three by changing ``api_base_url``. This module holds the settings doctype controller plus
the pure, framework-light helpers the v2 controller relies on:

- ``to_minor_units`` / ``from_minor_units`` — Lyra amounts are in the currency's smallest unit.
- ``verify_kr_hash`` — HMAC-SHA256 verification of a signed ``kr-answer`` (IPN / browser return).
- ``parse_ipn_body`` — decode a notification body into one canonical shape, whether it arrived as
  JSON (REST notification) or ``application/x-www-form-urlencoded`` (form notification).
"""

import hmac
import json
from hashlib import sha256
from urllib.parse import parse_qs, quote

import frappe
from frappe import _
from frappe.utils import call_hook_method, flt, get_url

from payments.utils import create_payment_gateway
from payments.utils.utils import PaymentGatewayController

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
	"""Convert a decimal amount to Lyra's integer minor units (EUR 50.00 → 5000, JPY 500 → 500)."""
	factor = 10 ** currency_exponent(currency)
	return int(round(flt(amount) * factor))


def from_minor_units(value, currency: str) -> float:
	"""Inverse of :func:`to_minor_units`."""
	factor = 10 ** currency_exponent(currency)
	return flt(value) / factor


def verify_kr_hash(kr_answer_raw: str, kr_hash: str, key: str) -> bool:
	"""Return True when ``kr_hash`` is the HMAC-SHA256 of ``kr_answer_raw`` under ``key``.

	Lyra signs the ``kr-answer`` string, but transmits it with forward slashes escaped (``\\/``); the
	hash is computed over the *unescaped* form. Replacing ``\\/`` → ``/`` is idempotent, so it is safe
	to apply even to a JSON-notification body where the parser already unescaped them.
	"""
	if not (kr_answer_raw and kr_hash and key):
		return False
	normalized = kr_answer_raw.replace("\\/", "/")
	computed = hmac.new(key.encode(), normalized.encode(), sha256).hexdigest()
	return hmac.compare_digest(computed, kr_hash)


def parse_ipn_body(raw: str) -> dict:
	"""Decode a Lyra notification body into one canonical dict, regardless of transport format.

	Lyra delivers the notification either as JSON (``{"kr-answer": "<json string>", "kr-hash": ...}``,
	the REST API notification) or form-encoded (``kr-answer=<json>&kr-hash=...``, the legacy form
	notification). Both carry a ``kr-answer`` *string* that is itself JSON — kept intact for signature
	verification and parsed for convenience.

	Returns ``{"kr-hash", "kr-hash-key", "kr-hash-algorithm", "kr-answer-type", "kr-answer-raw",
	"kr-answer"}`` where ``kr-answer-raw`` is the signed string and ``kr-answer`` is its parsed object.
	"""
	raw = (raw or "").strip()
	if not raw:
		return {}

	if raw[:1] in "{[":
		outer = json.loads(raw)
	else:
		outer = {k: v[0] for k, v in parse_qs(raw).items()}

	answer_raw = outer.get("kr-answer")
	answer: dict = {}
	if isinstance(answer_raw, str) and answer_raw:
		try:
			answer = json.loads(answer_raw)
		except (ValueError, TypeError):
			answer = {}
	elif isinstance(answer_raw, dict):
		# A JSON notification that promoted kr-answer to a nested object (signature can't apply, but the
		# payload is still usable to identify and re-poll the session).
		answer = answer_raw
		answer_raw = json.dumps(answer_raw, separators=(",", ":"))

	return {
		"kr-hash": outer.get("kr-hash"),
		"kr-hash-key": outer.get("kr-hash-key"),
		"kr-hash-algorithm": outer.get("kr-hash-algorithm"),
		"kr-answer-type": outer.get("kr-answer-type"),
		"kr-answer-raw": answer_raw,
		"kr-answer": answer,
	}


class LyraSettings(PaymentGatewayController):
	def validate(self):
		self.api_base_url = (self.api_base_url or "").rstrip("/")
		field = self._password_field()
		if not (self.get(field) or self.get_password(field, raise_exception=False)):
			frappe.throw(_("The password is required when the gateway is in {0} mode.").format(self.mode))

	def on_update(self):
		gateway = "Lyra-" + self.gateway_name
		create_payment_gateway(gateway, settings="Lyra Settings", controller=self.gateway_name)
		call_hook_method("payment_gateway_enabled", gateway=gateway)

		webhook_url = get_url("/api/method/payments.webhooks.handle") + "?gateway=" + quote(gateway)
		if self.webhook_url != webhook_url:
			self.db_set("webhook_url", webhook_url)

	def _password_field(self) -> str:
		return "production_password" if self.mode == "Production" else "test_password"

	def get_api_password(self) -> str | None:
		return self.get_password(self._password_field(), raise_exception=False)

	def get_shop_id(self) -> str:
		return self.shop_id

	def validate_transaction_currency(self, currency: str):
		if not currency or len(currency) != 3 or not currency.isalpha():
			frappe.throw(_("Lyra requires a 3-letter ISO 4217 currency code, got '{0}'.").format(currency))

	def get_charges_api(self):
		from payments.payment_gateways.doctype.lyra_settings.api import LyraChargesAPI

		return LyraChargesAPI(self)

	def get_orders_api(self):
		from payments.payment_gateways.doctype.lyra_settings.api import LyraOrdersAPI

		return LyraOrdersAPI(self)

	def get_transactions_api(self):
		from payments.payment_gateways.doctype.lyra_settings.api import LyraTransactionsAPI

		return LyraTransactionsAPI(self)

	@frappe.whitelist()
	def import_jrfi(self, content: str) -> dict:
		"""Parse an uploaded Lyra JRFI settlement file into a draft Payout for review.

		Staged as a draft, never auto-booked: booking a payout's Journal Entry needs the Mode of Payment
		Account accounts configured and is an explicit submit. A wire-total mismatch is flagged as
		``Discrepancy`` with the parser warnings recorded on the payout.
		"""
		from payments.payment_gateways.doctype.lyra_settings.lyra_controller import ingest_jrfi

		return ingest_jrfi("Lyra-" + self.gateway_name, content, submit=False)

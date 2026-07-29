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

	# ---- card on file ----------------------------------------------------
	def get_registered_card_token(self, customer: str, payment_gateway: str) -> str | None:
		"""The card alias registered for ``customer`` on ``payment_gateway``, if there is one."""
		if not customer:
			return None

		references = frappe.get_cached_doc("Customer", customer).get(
			"payment_gateways_references", {"payment_gateway": payment_gateway}, limit=1
		)
		return references[0].payment_method_id if references else None

	def register_card_token(self, customer: str, payment_gateway: str, token: str) -> None:
		"""Upsert a customer's card alias for this gateway.

		Idempotent on purpose: the token is captured from whichever payload settles the session, and a
		webhook and a poll routinely deliver the same one.

		The child row is written directly rather than through the parent, as Stripe does: this runs
		while a payment is settling, and a full ``Customer.save()`` would put that customer's own
		validation — or a timestamp clash with a concurrent webhook — between us and booking the money.

		Lyra keeps no customer object of its own — the alias is bound to the ``customer.reference`` the
		order carried, which is the Customer name — so that is what ``customer_id`` holds.
		"""
		values = {"customer_id": customer, "payment_method": "card", "payment_method_id": token}
		existing = frappe.db.get_value(
			"Payment Gateways References",
			{"parenttype": "Customer", "parent": customer, "payment_gateway": payment_gateway},
			["name", "payment_method_id"],
			as_dict=True,
		)

		if existing:
			if existing.payment_method_id == token:
				return
			frappe.db.set_value("Payment Gateways References", existing.name, values)
		else:
			reference = frappe.new_doc("Payment Gateways References")
			reference.update(
				{
					"parenttype": "Customer",
					"parentfield": "payment_gateways_references",
					"parent": customer,
					"payment_gateway": payment_gateway,
					**values,
				}
			)
			reference.insert(ignore_permissions=True)

		# The row went straight to the database, so the parent's cached document — which is what
		# get_registered_card_token and can_make_immediate_payment read — is now stale.
		frappe.clear_document_cache("Customer", customer)

	def immediate_payment_processing(
		self, reference, customer, amount, currency, description, metadata, transaction_date=None
	):
		"""Charge a customer's registered card without them — ERPNext's off-session entry point.

		Called by ``PaymentRequest.get_immediate_payment_for_gateway`` once
		``can_make_immediate_payment`` has seen a registered card, which is how a Subscription renews
		itself. The work is delegated to the v2 controller so the charge produces a Payment Session Log
		like every other Lyra payment, and is reconciled by the same machinery.
		"""
		from payments.controllers import PaymentController

		payment_request = frappe.get_doc("Payment Request", reference)
		token = self.get_registered_card_token(customer, payment_request.payment_gateway)
		if not token:
			frappe.throw(
				_(
					"{0} has no card registered with {1}, so this payment cannot be charged automatically."
				).format(customer, payment_request.payment_gateway)
			)

		# The session is built from the request, like a hosted checkout, but charges the amount the
		# caller asked for rather than re-deriving it.
		tx_data = payment_request.get_tx_data()
		tx_data.update({"amount": flt(amount), "currency": currency})

		controller = PaymentController.for_gateway(payment_request.payment_gateway)
		gateway_reference = controller.charge_saved_token(tx_data, token)
		if payment_request.meta.has_field("payment_session_log"):
			payment_request.db_set("payment_session_log", controller.psl.name)
		return gateway_reference

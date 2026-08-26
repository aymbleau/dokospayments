# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

"""Stancer v2 controller — hosted payment-intent redirect.

The Payment Session Log's ``correlation_id`` is sent as the Stancer ``order_id``, so webhook events
(which carry the payment/intent ``order_id``) map back to the session. Signatures are verified with
Stancer's timestamped HMAC.
"""

import hmac
from datetime import datetime, timezone

from frappe.utils import get_url

from payments.controllers.payment_controller import PaymentController
from payments.payment_gateways.doctype.stancer_settings.api import StancerPaymentIntent
from payments.payment_gateways.doctype.stancer_settings.stancer_settings import (
	PAYMENT_STATUSES,
	sanitize_stancer_description,
	sanitize_stancer_order_id,
	validate_stancer_currency,
	validate_stancer_return_url,
)
from payments.types import RemoteServerInitiationPayload, SessionStates
from payments.utils.currency import to_minor_units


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
		import frappe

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
		import frappe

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
		import frappe

		obj = ((decoded or {}).get("data") or {}).get("object") or {}
		order_id = obj.get("order_id")
		if order_id:
			psl = frappe.db.get_value("Payment Session Log", {"correlation_id": order_id})
			if psl:
				return psl
		return super().find_session_log(decoded)

	# ---- reconciler poll ------------------------------------------------
	def _fetch_remote_state(self, psl):
		payment = self.settings.get_processed_payment(psl.gateway_reference)
		status = (payment or {}).get("status")
		if status in PAYMENT_STATUSES["success"]:
			return SessionStates.PAID, {"_polled": True, "status": status}
		if status in PAYMENT_STATUSES["failure"]:
			return SessionStates.FAILED, {"_polled": True, "status": status}
		return SessionStates.PROCESSING, {"_polled": True, "status": status}

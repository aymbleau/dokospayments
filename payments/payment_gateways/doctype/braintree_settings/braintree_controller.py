# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

"""Braintree v2 controller — the "no webhooks" gateway.

Braintree has no webhooks: confirmation is the synchronous result of ``transaction.sale`` (driven
from the checkout return page via ``process_sale``), and the scheduled reconciler polling
``transaction.find`` is the safety net. ``process_sale`` refuses to charge twice for the same session
(the fix for the v1 page-refresh double-charge) and also passes ``order_id = correlation_id`` for
gateway-side deduplication.
"""

from frappe.utils import get_url

from payments.controllers.payment_controller import PaymentController
from payments.types import RemoteServerInitiationPayload, SessionStates

_SUCCESS = {"authorized", "submitted_for_settlement", "settling", "settled", "settlement_confirmed"}
_FAILURE = {"processor_declined", "gateway_rejected", "failed", "voided", "settlement_declined"}


class BraintreeController(PaymentController):
	HAS_WEBHOOKS = False

	def _idempotency_key(self, psl):
		return psl.correlation_id

	# ---- initiate / start ----------------------------------------------
	def _initiate(self, psl, tx_data) -> RemoteServerInitiationPayload:
		# The Client SDK collects the payment nonce; the charge happens on return via process_sale.
		return RemoteServerInitiationPayload(
			redirect_url=get_url(f"/braintree_checkout?psl={psl.correlation_id}"), raw={}
		)

	def _start(self, psl) -> str:
		return get_url(f"/braintree_checkout?psl={psl.correlation_id}")

	def process_sale(self, psl, nonce, amount=None):
		"""Charge the collected nonce exactly once and settle the session synchronously."""
		# Idempotency guard: a page refresh / double submit must not create a second charge.
		if psl.gateway_reference:
			return self._proceeded(psl)

		self.settings.get_merchant_account()
		result = self.settings.gateway.transaction.sale(
			{
				"amount": str(amount if amount is not None else psl.amount),
				"payment_method_nonce": nonce,
				"options": {"submit_for_settlement": True},
				"merchant_account_id": self.settings.merchant_account.id,
				"order_id": psl.correlation_id,
			}
		)

		transaction = getattr(result, "transaction", None)
		if transaction is not None and getattr(transaction, "id", None):
			psl.db_set("gateway_reference", transaction.id)

		state = SessionStates.PAID if result.is_success else SessionStates.FAILED
		psl.transition(state, source="redirect")
		if state == SessionStates.PAID:
			self.on_paid(psl)
		else:
			self.on_failed(psl)
		return self._proceeded(psl)

	# ---- webhooks: none -------------------------------------------------
	def _verify_webhook_signature(self, request) -> bool:
		return False

	def _parse_webhook_event(self, request):
		raise NotImplementedError("Braintree has no webhooks")

	def _map_remote_state(self, decoded) -> SessionStates:
		status = (decoded or {}).get("status")
		if status in _SUCCESS:
			return SessionStates.PAID
		if status in _FAILURE:
			return SessionStates.FAILED
		return SessionStates.PROCESSING

	# ---- reconciler poll (the safety net) ------------------------------
	def _fetch_remote_state(self, psl):
		if not psl.gateway_reference:
			return SessionStates.PROCESSING, {"_polled": True}
		transaction = self.settings.gateway.transaction.find(psl.gateway_reference)
		status = getattr(transaction, "status", None)
		return self._map_remote_state({"status": status}), {"_polled": True, "status": status}

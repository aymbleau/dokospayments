# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

"""The v2 payment controller — a template-method base every gateway adapter subclasses.

ERPNext's ``Payment Request`` already calls the three classmethods below (see
``payment_request.py``: ``PaymentController.initiate`` / ``PaymentController.get_payment_url`` and
``payments.utils.is_v2_gateway``); their signatures are therefore load-bearing.

The base owns all state, idempotency, and reconciliation logic. A concrete gateway supplies only the
adapter methods (``_initiate``, ``_start``, ``_map_remote_state``, ``_fetch_remote_state``,
``_verify_webhook_signature``, ``_parse_webhook_event`` …). No gateway is migrated in this phase, so
``is_v2_gateway`` returns False everywhere and this code path stays dormant behind the v1 flow.
"""

from __future__ import annotations

import dataclasses

import frappe
from frappe import _

from payments.types import (
	FlowType,
	Proceeded,
	Processed,
	RemoteServerInitiationPayload,
	SessionStates,
	TxData,
)


def _as_dict(tx_data) -> dict:
	"""Normalise tx_data (a TxData dataclass or a frappe._dict / plain dict) to a plain dict."""
	if dataclasses.is_dataclass(tx_data) and not isinstance(tx_data, type):
		return dataclasses.asdict(tx_data)
	return dict(tx_data)


def get_v2_controller_class(gateway_settings: str):
	"""Resolve the concrete controller class registered for a gateway-settings doctype.

	Registration is data-driven via the ``payment_v2_controllers`` hook:
	``{"Stripe Settings": "payments.payment_gateways.doctype.stripe_settings.stripe_controller.StripeController"}``.
	Returns None when the gateway has no v2 controller (i.e. it is still a v1 gateway).
	"""
	if not gateway_settings:
		return None
	mapping = frappe.get_hooks("payment_v2_controllers") or {}
	# frappe.get_hooks returns lists; take the last registered path for a key.
	dotted = mapping.get(gateway_settings)
	if isinstance(dotted, list | tuple):
		dotted = dotted[-1] if dotted else None
	if not dotted:
		return None
	return frappe.get_attr(dotted)


class PaymentController:
	"""Base controller. Concrete gateways subclass this and implement the adapter methods."""

	def __init__(self, gateway: str, settings=None, psl=None):
		self.gateway = gateway
		self.settings = settings
		self.psl = psl

	# ------------------------------------------------------------------
	# Entry points called by ERPNext (signatures are load-bearing)
	# ------------------------------------------------------------------
	@classmethod
	def initiate(cls, tx_data, gateway: str):
		"""Create a Payment Session Log and ask the gateway to create its payment object.

		Returns ``(controller, psl_name)`` — matches ERPNext ``payment_request.py``.
		"""
		controller = cls.for_gateway(gateway)
		psl = controller._create_psl(tx_data, gateway)
		controller.psl = psl

		payload = controller._initiate(psl, controller._tx_data_obj(tx_data))
		if not isinstance(payload, RemoteServerInitiationPayload):
			payload = RemoteServerInitiationPayload(raw=payload or {})

		updates = {"initiation_payload": frappe.as_json(payload.raw or {})}
		if payload.gateway_reference:
			updates["gateway_reference"] = payload.gateway_reference
		psl.db_set(updates)
		psl.transition(SessionStates.INITIATED, source="system", message=_("Payment initiated"))

		return controller, psl.name

	@classmethod
	def get_payment_url(cls, psl_name: str) -> str:
		"""Return the browser-facing checkout URL for a Payment Session Log."""
		psl = frappe.get_doc("Payment Session Log", psl_name)
		controller = cls.for_gateway(psl.payment_gateway)
		controller.psl = psl
		url = controller._start(psl)
		# The user is now being sent to the gateway; record it (idempotent if already past Started).
		psl.transition(SessionStates.STARTED, source="user", message=_("Redirected to gateway"))
		return url

	@classmethod
	def for_gateway(cls, gateway: str) -> PaymentController:
		"""Instantiate the concrete controller registered for ``gateway``."""
		from payments.utils import get_payment_gateway_controller

		gateway_settings = frappe.get_cached_value("Payment Gateway", gateway, "gateway_settings")
		controller_cls = get_v2_controller_class(gateway_settings)
		if controller_cls is None:
			frappe.throw(_("No v2 payment controller is registered for gateway {0}").format(gateway))
		settings = get_payment_gateway_controller(gateway)
		return controller_cls(gateway, settings=settings)

	# ------------------------------------------------------------------
	# Template methods — the base implements these; gateways do not override.
	# ------------------------------------------------------------------
	def _create_psl(self, tx_data, gateway: str):
		data = _as_dict(tx_data)
		psl = frappe.new_doc("Payment Session Log")
		psl.payment_gateway = gateway
		psl.mode_of_payment = data.get("mode_of_payment")
		psl.reference_doctype = data.get("reference_doctype")
		psl.reference_docname = data.get("reference_docname")
		psl.amount = data.get("amount")
		psl.currency = data.get("currency")
		psl.flow_type = (
			FlowType.MANDATE_SETUP.value if self._should_have_mandate(data) else FlowType.CHECKOUT.value
		)
		psl.tx_data = frappe.as_json(data)
		psl.insert(ignore_permissions=True)
		# correlation_id is assigned in before_insert, so derive the idempotency key after insert.
		key = self._idempotency_key(psl)
		if key:
			psl.db_set("idempotency_key", key)
		return psl

	def process_response(self, psl, payload: dict, source: str) -> Processed:
		"""Single entry point for redirect, webhook and poll: map → transition → settle."""
		if payload is not None:
			psl.db_set("latest_gateway_payload", frappe.as_json(payload))
			self._capture_gateway_ids(psl, payload)

		new_state = self._map_remote_state(payload)
		event_id = self._event_id(payload)
		changed = psl.transition(new_state, source=source, event_id=event_id)

		if psl.status == SessionStates.PAID.value:
			self.on_paid(psl)
		elif psl.status in (SessionStates.FAILED.value, SessionStates.ERROR.value):
			self.on_failed(psl)

		return Processed(psl_name=psl.name, new_state=SessionStates(psl.status), changed=changed)

	def on_paid(self, psl) -> Proceeded:
		"""Create the downstream Payment Entry exactly once (the single-PE guard)."""
		# Lock the row and re-read: a concurrent redirect + webhook must not both create a PE.
		frappe.db.get_value("Payment Session Log", psl.name, "payment_entry", for_update=True)
		psl.reload()
		if psl.payment_entry:
			return self._proceeded(psl)

		ref = self._reference_document(psl)
		payment_entry = None
		if ref is not None:
			if hasattr(ref, "on_payment_paid"):
				payment_entry = ref.on_payment_paid(psl)
			elif hasattr(ref, "run_method"):
				# Bridge to the existing v1 callback until the Phase 6 protocol lands.
				ref.run_method("on_payment_authorized", "Paid", psl.gateway_reference)
				payment_entry = getattr(ref, "flags", frappe._dict()).get("created_payment_entry")
				if not payment_entry:
					payment_entry = self._find_payment_entry(psl)

		if payment_entry is not None:
			name = payment_entry if isinstance(payment_entry, str) else getattr(payment_entry, "name", None)
			if name:
				psl.db_set("payment_entry", name)

		return self._proceeded(psl)

	def _find_payment_entry(self, psl) -> str | None:
		"""Find the Payment Entry the v1 bridge just created, by the reference it was booked against.

		The bridge path cannot simply be trusted to hand it back. ERPNext's
		``PaymentRequest.set_as_paid`` *returns* the Payment Entry but never sets
		``flags.created_payment_entry``, so the ``getattr`` above always came up empty and
		``psl.payment_entry`` stayed NULL forever. Two things quietly broke as a result: the
		single-PE guard at the top of ``on_paid`` never short-circuited (the guarantee survived only
		because ``set_as_paid`` happens to dedup on ``reference_no``), and ``Payout Item.payment_entry``
		was never populated — which is the link fees-at-payout is booked through.

		``reference_no`` is the gateway's own id for the payment, which is exactly what ``set_as_paid``
		files it under, so it is the right key to find it by.
		"""
		if not psl.gateway_reference:
			return None
		return frappe.db.get_value("Payment Entry", {"docstatus": 1, "reference_no": psl.gateway_reference})

	def on_failed(self, psl) -> Proceeded:
		ref = self._reference_document(psl)
		if ref is not None and hasattr(ref, "on_payment_failed"):
			ref.on_payment_failed(psl)
		return self._proceeded(psl)

	def reconcile(self, psl, source: str = "poller") -> Processed:
		"""Poll the gateway for the authoritative state (driven by the scheduled reconciler).

		Unlike process_response, the poller trusts the mapped state returned by _fetch_remote_state
		directly rather than re-deriving it from an event payload. ``source`` says *why* we polled: the
		reconciler polls on a timer, but the return page and an unverified webhook poll too, and the
		log line should record which.
		"""
		state, payload = self._fetch_remote_state(psl)
		if payload is not None:
			psl.db_set("latest_gateway_payload", frappe.as_json(payload))
			self._capture_gateway_ids(psl, payload)

		state = state if isinstance(state, SessionStates) else SessionStates(state)
		changed = psl.transition(state, source=source)

		if psl.status == SessionStates.PAID.value:
			self.on_paid(psl)
		elif psl.status in (SessionStates.FAILED.value, SessionStates.ERROR.value):
			self.on_failed(psl)

		return Processed(psl_name=psl.name, new_state=SessionStates(psl.status), changed=changed)

	def _capture_gateway_ids(self, psl, payload: dict) -> None:
		"""Persist gateway ids that only appear once the payment settles. No-op by default.

		The id a gateway creates at checkout is not always the id its *payout* data keys on — Stripe
		hands out a Checkout Session (``cs_…``) up front but reports payouts against the charge
		(``ch_…``). Gateways in that position override this to record the settled id in
		``gateway_charge_id``, which is what lets payout items find their way back to a session.
		"""
		return None

	def find_session_log(self, decoded: dict):
		"""Resolve the Payment Session Log a webhook event belongs to.

		Default: match the event object's id against ``gateway_reference``. Gateways whose events do
		not carry a stable reference (e.g. Stripe Checkout, where a session becomes a PaymentIntent)
		override this to match on a correlation id carried in the event metadata.
		"""
		obj = ((decoded or {}).get("data") or {}).get("object") or {}
		ref = obj.get("id")
		if ref:
			return frappe.db.get_value("Payment Session Log", {"gateway_reference": ref})
		return None

	# ------------------------------------------------------------------
	# Small helpers
	# ------------------------------------------------------------------
	def _reference_document(self, psl):
		if psl.reference_doctype and psl.reference_docname:
			return frappe.get_doc(psl.reference_doctype, psl.reference_docname)
		return None

	def _proceeded(self, psl) -> Proceeded:
		if psl.status == SessionStates.PAID.value:
			return Proceeded(redirect_to="/payment-success", psl_name=psl.name)
		return Proceeded(
			redirect_to="/payment-failed", message=self._render_failure_message(psl), psl_name=psl.name
		)

	def _tx_data_obj(self, tx_data) -> TxData:
		if isinstance(tx_data, TxData):
			return tx_data
		data = _as_dict(tx_data)
		known = {f.name for f in dataclasses.fields(TxData)}
		return TxData(**{k: v for k, v in data.items() if k in known})

	def _event_id(self, payload):
		try:
			return self._parse_webhook_event(payload)[0]
		except Exception:
			return None

	# ------------------------------------------------------------------
	# Adapter contract — every concrete gateway MUST implement these.
	# ------------------------------------------------------------------
	def _should_have_mandate(self, tx_data: dict) -> bool:
		return False

	def _idempotency_key(self, psl) -> str | None:
		return psl.correlation_id

	def _initiate(self, psl, tx_data: TxData) -> RemoteServerInitiationPayload:
		raise NotImplementedError

	def _start(self, psl) -> str:
		raise NotImplementedError

	def _verify_webhook_signature(self, request) -> bool:
		raise NotImplementedError

	def _accept_unsigned_webhook(self, request) -> bool:
		"""May an event that failed signature verification still be used as a *hint*?

		Default False: an unsigned event is rejected outright, which is the right answer for every
		gateway that can sign. Some cannot — HelloAsso only issues signing keys to *partner* accounts,
		so a plain association account has no key to verify against.

		Returning True does NOT make the event trusted. The ingress will never read state out of an
		unverified body; it only uses it to identify the session and then re-fetches the authoritative
		state from the gateway's API. The worst an attacker can do is make us re-poll a session we
		already own, which is idempotent.
		"""
		return False

	def _decode_webhook_body(self, raw_body: str):
		"""Decode a persisted webhook body into the dict the controller's methods consume.

		Default: JSON, which is what every gateway on this platform sends. Overridden by gateways
		whose notifications are not JSON — Lyra's IPN, for instance, is ``application/x-www-form-urlencoded``
		(``kr-answer=<json>&kr-hash=<sig>``), so its controller decodes the form body here instead.
		"""
		return frappe.parse_json(raw_body or "{}")

	def _parse_webhook_event(self, request):
		raise NotImplementedError

	def _map_remote_state(self, decoded) -> SessionStates:
		raise NotImplementedError

	def _fetch_remote_state(self, psl):
		raise NotImplementedError

	def _capture(self, psl) -> dict:
		raise NotImplementedError

	def _refund(self, psl, amount) -> dict:
		raise NotImplementedError

	def _fetch_payout(self, gateway_payout_id) -> dict:
		raise NotImplementedError

	def _render_failure_message(self, psl) -> str | None:
		return None

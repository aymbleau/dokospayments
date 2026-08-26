# Copyright (c) 2026, Dokos SAS and Contributors
# License: GNU General Public License v3. See license.txt

"""Signed webhook bodies for the integration tests.

Microcks mocks the gateways' **outbound** APIs. Webhooks go the other way: the gateway POSTs to us,
and the ingress (``payments.webhooks.handle``) verifies a signature before believing a single byte.
So no mock server can supply them — a test has to *be* the gateway: build the body, sign it with the
same secret the settings doc was seeded with, and post it through the real ingress.

Each signer below mirrors exactly what the corresponding ``_verify_webhook_signature`` checks, so a
fixture cannot silently drift away from its verifier. Where the production code already exposes the
signing primitive (Stancer's ``compute``), we reuse it rather than reimplement it.

Two gateways have no signer here, on purpose:

- **PayPal** verifies by *calling PayPal* (``POST /v1/notifications/verify-webhook-signature``), so
  the verdict comes from the mock, not from a local HMAC.
- **Braintree** has no webhooks at all (``BraintreeController.HAS_WEBHOOKS = False``); its
  ``_verify_webhook_signature`` returns False unconditionally, so the only thing to test is that any
  body posted for it is rejected.
"""

import hashlib
import hmac
import json
import time
from datetime import datetime, timezone
from urllib.parse import urlencode

# A HelloAsso notification is only accepted unsigned when it comes from HelloAsso's own egress IPs
# (see HELLOASSO_IPS in helloasso_controller.py). Frappe reads the client address from the first
# X-Forwarded-For entry, so that is what the tests set.
HELLOASSO_TRUSTED_IP = "51.138.206.200"
HELLOASSO_UNTRUSTED_IP = "203.0.113.7"  # TEST-NET-3, guaranteed never routable


def _body(payload: dict) -> bytes:
	"""Serialise once. The signature covers these exact bytes, so callers must post *this* object."""
	return json.dumps(payload).encode()


def stripe_signed(payload: dict, secret: str) -> tuple[bytes, dict]:
	"""Sign as `stripe.Webhook.construct_event` expects: HMAC-SHA256 over ``b"{ts}." + body``."""
	body = _body(payload)
	timestamp = int(time.time())
	signature = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
	return body, {"Stripe-Signature": f"t={timestamp},v1={signature}"}


def stancer_signed(payload: dict, secret_hex: str) -> tuple[bytes, dict]:
	"""Sign with Stancer's own `compute()`, so the fixture and the verifier can never disagree.

	``secret_hex`` must be a hex string — `compute` does ``bytes.fromhex(secret)`` on it.
	"""
	from payments.payment_gateways.doctype.stancer_settings import compute

	body = _body(payload)
	date = datetime.now(tz=timezone.utc)
	signature = compute(secret_hex, body, date)
	return body, {"Stancer-Signature": f"t={int(date.timestamp())},v1={signature}"}


def gocardless_signed(payload: dict, secret: str) -> tuple[bytes, dict]:
	"""Sign as `gocardless_pro.Webhook.parse` expects: HMAC-SHA256 hex over the raw body."""
	body = _body(payload)
	signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
	return body, {"Webhook-Signature": signature}


def helloasso_signed(payload: dict, secret: str) -> tuple[bytes, dict]:
	"""Sign as `HelloAssoController._verify_webhook_signature` expects (X-HA-Signature)."""
	body = _body(payload)
	signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
	return body, {"X-HA-Signature": signature}


def _lyra_envelope(payload: dict, secret: str) -> dict:
	"""The fields a Lyra notification carries, whatever transport delivers them.

	`kr-answer` is transmitted with its slashes escaped, but signed *unescaped* — which is exactly the
	asymmetry `verify_kr_hash` undoes, so the fixture has to reproduce both halves.
	"""
	kr_answer = json.dumps(payload, separators=(",", ":")).replace("/", "\\/")
	return {
		"kr-answer": kr_answer,
		"kr-hash": hmac.new(
			secret.encode(), kr_answer.replace("\\/", "/").encode(), hashlib.sha256
		).hexdigest(),
		"kr-hash-key": "password",
		"kr-hash-algorithm": "sha256_hmac",
	}


def lyra_signed(payload: dict, secret: str) -> tuple[bytes, dict]:
	"""A Lyra REST notification — the envelope as JSON."""
	return _body(_lyra_envelope(payload, secret)), {"Content-Type": "application/json"}


def lyra_signed_form(payload: dict, secret: str) -> tuple[bytes, dict]:
	"""The legacy form notification — the same fields urlencoded, and `_decode_webhook_body`'s reason
	to exist: Lyra still delivers some notifications as `application/x-www-form-urlencoded`."""
	body = urlencode(_lyra_envelope(payload, secret)).encode()
	return body, {"Content-Type": "application/x-www-form-urlencoded"}


def helloasso_unsigned(payload: dict, *, from_helloasso: bool = True) -> tuple[bytes, dict]:
	"""An unsigned HelloAsso notification — the *unverified* bucket of the trust model.

	A keyless account has nothing to sign with, so the ingress falls back to asking the controller
	whether the event may still be used as a *hint*; HelloAsso's answer is "only from our IPs".
	Set ``from_helloasso=False`` to come from somewhere else, which must be rejected outright.
	"""
	body = _body(payload)
	ip = HELLOASSO_TRUSTED_IP if from_helloasso else HELLOASSO_UNTRUSTED_IP
	return body, {"X-Forwarded-For": ip}


def tampered(body: bytes, headers: dict) -> tuple[bytes, dict]:
	"""Keep a valid signature but change the body under it — the classic forgery."""
	payload = json.loads(body)

	# Lyra's signature covers only the `kr-answer` string, not the outer envelope. Tampering with the
	# envelope (the `else` branch below) would leave those signed bytes untouched and the signature
	# would still verify — so tamper with the answer itself, re-escaped exactly as Lyra transmits it.
	if isinstance(payload.get("kr-answer"), str):
		answer = json.loads(payload["kr-answer"])
		answer["_tampered"] = True
		payload["kr-answer"] = json.dumps(answer, separators=(",", ":")).replace("/", "\\/")
	else:
		payload["_tampered"] = True

	return _body(payload), headers


# ---------------------------------------------------------------------------------------- payloads
# Event bodies shaped like the real thing, parameterised by the ids the mock specs answer to.


def stripe_event(event_type: str, *, session_id: str, correlation_id: str, event_id: str) -> dict:
	"""A Stripe event. `StripeController.find_session_log` matches on `metadata.psl`."""
	return {
		"id": event_id,
		"type": event_type,
		"data": {
			"object": {
				"id": session_id,
				"object": "checkout.session",
				"metadata": {"psl": correlation_id},
			}
		},
	}


def stancer_event(event_type: str, *, payment_id: str, correlation_id: str, event_id: str) -> dict:
	"""A Stancer event. The correlation id rides in `order_id`."""
	return {
		"id": event_id,
		"type": event_type,
		"data": {"object": {"id": payment_id, "order_id": correlation_id, "status": "to_capture"}},
	}


def gocardless_event(action: str, *, payment_id: str, event_id: str) -> dict:
	"""A GoCardless delivery. It is an **envelope** — `{"events": [...]}`, never a bare event — and
	the SDK's own parser will not accept anything else. `find_session_log` then matches the event's
	`links.payment` to the session's `gateway_reference`."""
	return {
		"events": [
			{
				"id": event_id,
				"resource_type": "payments",
				"action": action,
				"links": {"payment": payment_id},
			}
		]
	}


def paypal_event(event_type: str, *, correlation_id: str, resource_id: str, event_id: str) -> dict:
	"""A PayPal event. `find_session_log` matches on `custom_id` — the order, its capture and any
	refund all have different ids, so the object id alone would lose the session."""
	return {
		"id": event_id,
		"event_type": event_type,
		"resource": {"id": resource_id, "custom_id": correlation_id},
	}


def lyra_payment(
	*,
	correlation_id: str,
	uuid: str | None = None,
	status: str = "PAID",
	detailed_status: str = "AUTHORISED",
	operation_type: str = "DEBIT",
	amount: int = 10000,
	currency: str = "EUR",
) -> dict:
	"""A Lyra Payment object, the payload behind `kr-answer`. `find_session_log` reads the correlation
	id from `orderDetails.orderId` first, falling back to `orderDetails.metadata.psl`.

	The ``_type`` fields are real Lyra fields, kept here on purpose: they are the payload's only
	slashes, so without them `lyra_signed`'s `.replace("/", "\\/")` would be a no-op and the escaping
	path — the thing `verify_kr_hash` exists to undo — would never be exercised.

	The transaction ``uuid`` defaults to one derived from the correlation id, never a constant:
	`_synthesize_event_id` builds the event id from `uuid:status:detailedStatus`, and the ingress dedups
	on `(gateway, event_id)` — a constant uuid would make every session's event look like a replay of
	the previous one.
	"""
	return {
		"_type": "V4/Payment",
		"orderStatus": status,
		"orderDetails": {"orderId": correlation_id, "metadata": {"psl": correlation_id}},
		"transactions": [
			{
				"_type": "V4/Transaction",
				"uuid": uuid or f"txn_{correlation_id}",
				"operationType": operation_type,
				"status": status,
				"detailedStatus": detailed_status,
				"amount": amount,
				"currency": currency,
			}
		],
	}


def helloasso_notification(*, correlation_id: str, payment_id: int, state: str) -> dict:
	"""A HelloAsso notification.

	There is no event id, so the controller synthesises one from type+object+state. The correlation id
	comes back nested on the order's metadata (``_correlation_id`` also accepts it at the top level or
	on ``data.metadata``) — that is the *only* part of an unverified body the ingress is allowed to
	act on, and even then only to find the session.
	"""
	return {
		"eventType": "Payment",
		"data": {
			"id": payment_id,
			"state": state,
			"order": {"metadata": {"psl": correlation_id}},
		},
	}

# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

"""PayPal REST API wrapper (Orders v2 / Subscriptions v2).

The v1 integration speaks the **deprecated** NVP / Express Checkout API
(``api-3t.paypal.com/nvp``, ``VERSION=98``), which has no real webhooks and no signature
verification. This wrapper targets the current REST API instead:

- OAuth2 client-credentials token (cached for its lifetime, refreshed early)
- Orders v2 — create / capture / get
- Subscriptions v2 — for mandate-style recurring authorisation
- ``verify-webhook-signature`` — real, server-side webhook authentication
- Transaction search — the source of settled fee data for payout ingestion

Everything is a thin, testable HTTP surface: the controller holds the payment logic.
"""

import base64
from datetime import datetime, timedelta

import frappe
import requests
from frappe import _

from payments._microcks import microcks_base_url

LIVE = "https://api-m.paypal.com"
SANDBOX = "https://api-m.sandbox.paypal.com"

# Refresh a little before real expiry so a long request cannot straddle the boundary.
_TOKEN_SKEW = timedelta(seconds=60)


class PayPalAPI:
	def __init__(self, settings):
		self.settings = settings
		self.base_url = microcks_base_url("PayPal") or (SANDBOX if settings.get("paypal_sandbox") else LIVE)
		self._token = None
		self._token_expires_at = None

	# ---- auth -----------------------------------------------------------
	def _basic_auth(self) -> str:
		client_id = self.settings.get("client_id")
		secret = self.settings.get_password("client_secret", raise_exception=False)
		if not client_id or not secret:
			frappe.throw(_("PayPal client ID and secret are required for the REST (Orders v2) API."))
		raw = f"{client_id}:{secret}".encode()
		return base64.b64encode(raw).decode()

	def access_token(self) -> str:
		now = datetime.now()
		if self._token and self._token_expires_at and now < self._token_expires_at:
			return self._token

		response = requests.post(
			f"{self.base_url}/v1/oauth2/token",
			data={"grant_type": "client_credentials"},
			headers={
				"Authorization": f"Basic {self._basic_auth()}",
				"Content-Type": "application/x-www-form-urlencoded",
			},
			timeout=30,
		)
		response.raise_for_status()
		payload = response.json()

		self._token = payload["access_token"]
		self._token_expires_at = now + timedelta(seconds=int(payload.get("expires_in", 0))) - _TOKEN_SKEW
		return self._token

	def _request(self, method: str, path: str, json=None, params=None, headers=None) -> dict:
		merged = {
			"Authorization": f"Bearer {self.access_token()}",
			"Content-Type": "application/json",
		}
		if headers:
			merged.update(headers)

		response = requests.request(
			method, f"{self.base_url}{path}", json=json, params=params, headers=merged, timeout=30
		)
		response.raise_for_status()
		# 204 No Content (e.g. subscription cancel) has no body.
		return response.json() if response.content else {}

	# ---- Orders v2 ------------------------------------------------------
	def create_order(self, *, amount, currency, correlation_id, return_url, cancel_url, description=None):
		"""Create an order. ``custom_id`` carries our correlation id, so every later event maps back."""
		return self._request(
			"POST",
			"/v2/checkout/orders",
			json={
				"intent": "CAPTURE",
				"purchase_units": [
					{
						"custom_id": correlation_id,
						"description": description,
						"amount": {"currency_code": currency, "value": f"{amount:.2f}"},
					}
				],
				"payment_source": {
					"paypal": {
						"experience_context": {
							"return_url": return_url,
							"cancel_url": cancel_url,
							"user_action": "PAY_NOW",
						}
					}
				},
			},
			# PayPal deduplicates on this, so a retried create cannot produce a second order.
			headers={"PayPal-Request-Id": f"order-{correlation_id}"},
		)

	def get_order(self, order_id: str):
		return self._request("GET", f"/v2/checkout/orders/{order_id}")

	def capture_order(self, order_id: str, correlation_id: str | None = None):
		headers = {"PayPal-Request-Id": f"capture-{correlation_id}"} if correlation_id else None
		return self._request("POST", f"/v2/checkout/orders/{order_id}/capture", json={}, headers=headers)

	# ---- Subscriptions v2 -----------------------------------------------
	def create_subscription(self, *, plan_id, correlation_id, return_url, cancel_url, subscriber=None):
		"""Authorise recurring billing — the mandate-setup flow's remote object."""
		return self._request(
			"POST",
			"/v1/billing/subscriptions",
			json={
				"plan_id": plan_id,
				"custom_id": correlation_id,
				"subscriber": subscriber or {},
				"application_context": {
					"return_url": return_url,
					"cancel_url": cancel_url,
					"user_action": "SUBSCRIBE_NOW",
				},
			},
			headers={"PayPal-Request-Id": f"sub-{correlation_id}"},
		)

	def get_subscription(self, subscription_id: str):
		return self._request("GET", f"/v1/billing/subscriptions/{subscription_id}")

	# ---- webhooks -------------------------------------------------------
	def verify_webhook_signature(self, *, headers, body: str) -> bool:
		"""Ask PayPal to authenticate the event. There is no local HMAC to compute.

		Returns False on any missing header or transport error: an event we cannot authenticate is
		never treated as genuine.
		"""
		webhook_id = self.settings.get("webhook_id")
		if not webhook_id:
			return False

		required = {
			"auth_algo": headers.get("Paypal-Auth-Algo"),
			"cert_url": headers.get("Paypal-Cert-Url"),
			"transmission_id": headers.get("Paypal-Transmission-Id"),
			"transmission_sig": headers.get("Paypal-Transmission-Sig"),
			"transmission_time": headers.get("Paypal-Transmission-Time"),
		}
		if not all(required.values()):
			return False

		try:
			result = self._request(
				"POST",
				"/v1/notifications/verify-webhook-signature",
				json={**required, "webhook_id": webhook_id, "webhook_event": frappe.parse_json(body)},
			)
		except Exception:
			return False

		return result.get("verification_status") == "SUCCESS"

	# ---- payouts / settled fees -----------------------------------------
	def search_transactions(self, *, start_date, end_date, page_size=500):
		"""Transaction search is where PayPal exposes the real per-transaction fee.

		PayPal has no "payout" object the way Stripe does — funds sit in the PayPal balance and are
		withdrawn — so settled fees are read from the transaction history instead.
		"""
		return self._request(
			"GET",
			"/v1/reporting/transactions",
			params={
				"start_date": start_date,
				"end_date": end_date,
				"fields": "transaction_info",
				"page_size": page_size,
			},
		)

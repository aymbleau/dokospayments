# Copyright (c) 2024, Dokos SAS and contributors
# For license information, please see license.txt

"""HelloAsso API v5 wrapper.

Authentication is OAuth2 client-credentials, delegated to Frappe's ``Connected App`` (which caches the
access token in a ``Token Cache`` and re-mints it on expiry). Note the token endpoint lives at the root
(``/oauth2/token``), not under ``/v5``.

This client must work **outside an HTTP request**: the v2 reconciler and the webhook worker both call it
from a background job. So it raises on failure and never touches ``frappe.local.response`` or redirects —
the previous version raised ``frappe.Redirect`` from its constructor, which made it unusable in a worker.
"""

from typing import TYPE_CHECKING

import frappe
import requests
from frappe import _

from payments._microcks import microcks_base_url

if TYPE_CHECKING:
	from payments.payment_gateways.doctype.helloasso_settings.helloasso_settings import HelloAssoSettings

SANDBOX_URI = "https://api.helloasso-sandbox.com"
BASE_URI = "https://api.helloasso.com"

_TIMEOUT = 30


class HelloAssoAPI:
	def __init__(self, gateway):
		self.gateway: HelloAssoSettings = gateway

		if not self.gateway.connected_application:
			frappe.throw(_("Please save your HelloAsso settings again."))

		root = microcks_base_url("HelloAsso") or (SANDBOX_URI if self.gateway.use_sandbox else BASE_URI)
		self.base = f"{root}/v5/"

	# ---- auth ------------------------------------------------------------
	def _access_token(self, force_refresh: bool = False) -> str:
		if force_refresh:
			self._drop_cached_token()

		connected_app = frappe.get_doc("Connected App", self.gateway.connected_application)
		token = connected_app.get_backend_app_token()
		if not token:
			frappe.throw(_("Could not obtain a HelloAsso access token. Check the client ID and secret."))

		return token.get_password("access_token")

	def _drop_cached_token(self):
		"""Delete the cached backend token so the next call mints a fresh one.

		The Token Cache for a backend (service-principal) app is keyed on an empty user, hence the
		trailing dash — see ``ConnectedApp.get_token_cache``.
		"""
		frappe.delete_doc(
			"Token Cache",
			f"{self.gateway.connected_application}-",
			ignore_permissions=True,
			ignore_missing=True,
			force=True,
		)

	# ---- transport -------------------------------------------------------
	def _request(self, method: str, path: str, json=None, params=None) -> dict:
		"""Issue a request, retrying **once** on a 401 with a freshly minted token.

		HelloAsso access tokens are short-lived. A token can expire between the cache check and the
		call, and the cache can also be left stale by a sandbox/production switch — in both cases the
		fix is the same: throw the cached token away and mint a new one. Retry once, not in a loop, so
		a genuinely bad credential fails fast instead of hammering the token endpoint.
		"""
		url = f"{self.base}{path}"
		response = None

		for attempt in (0, 1):
			response = requests.request(
				method,
				url,
				json=json,
				params=params,
				headers={
					"Authorization": f"Bearer {self._access_token(force_refresh=bool(attempt))}",
					"Content-Type": "application/json",
				},
				timeout=_TIMEOUT,
			)
			if response.status_code != 401:
				break

		response.raise_for_status()
		# Some endpoints (webhook delete, refund) answer 204 with no body.
		return response.json() if response.content else {}

	# ---- verbs (kept for the v1 controller, which calls get/post directly) ----
	def get(self, url, params=None):
		return self._request("GET", url, params=params)

	def post(self, url, data=None):
		return self._request("POST", url, json=data or {})

	def put(self, url, data=None):
		return self._request("PUT", url, json=data or {})

	def patch(self, url, data=None):
		return self._request("PATCH", url, json=data or {})

	def delete(self, url):
		return self._request("DELETE", url)

	# ---- organizations ---------------------------------------------------
	def get_organizations(self) -> list[dict]:
		return self.get("users/me/organizations") or []

	# ---- checkout intents ------------------------------------------------
	def create_checkout_intent(self, slug: str, data: dict) -> dict:
		return self.post(f"organizations/{slug}/checkout-intents", data)

	def get_checkout_intent(self, slug: str, checkout_intent_id) -> dict:
		return self.get(f"organizations/{slug}/checkout-intents/{checkout_intent_id}")

	# ---- payments --------------------------------------------------------
	def get_payment(self, payment_id) -> dict:
		return self.get(f"payments/{payment_id}")

	def refund_payment(
		self, payment_id, *, comment: str | None = None, cancel_order: bool = False, send_mail: bool = True
	) -> dict:
		"""Refund a payment in full. HelloAsso refunds the whole payment; there is no partial refund."""
		return self.post(
			f"payments/{payment_id}/refund",
			{
				"comment": comment or "",
				"cancelOrder": cancel_order,
				"sendRefundMail": send_mail,
			},
		)

	# ---- partner webhook registration ------------------------------------
	def put_partner_notification(self, slug: str, url: str, notification_type: str | None = None) -> dict:
		"""Register (or replace) the notification URL for one organization.

		Partner-only API: a plain organization account gets a 403 here and must paste the URL into the
		HelloAsso back-office by hand. The response carries the ``signatureKey`` used to sign events.
		"""
		body = {"url": url}
		if notification_type:
			body["notificationType"] = notification_type
		return self.put(f"partners/me/api-notifications/organizations/{slug}", body)

	def delete_partner_notification(self, slug: str) -> dict:
		return self.delete(f"partners/me/api-notifications/organizations/{slug}")

from typing import TYPE_CHECKING

import frappe
from frappe import _
from frappe.integrations.utils import make_post_request
from requests.auth import HTTPBasicAuth

from payments._microcks import lyra_base_url

if TYPE_CHECKING:
	from payments.payment_gateways.doctype.lyra_settings.lyra_settings import LyraSettings

# Every Lyra web service is a POST to a named operation under this path.
_API_PATH = "/api-payment/V4/"


class LyraAPIError(Exception):
	"""A Lyra web service returned ``status: ERROR`` (or an unexpected body)."""

	def __init__(self, web_service, error_code, message, detailed_message=None):
		self.web_service = web_service
		self.error_code = error_code
		self.detailed_message = detailed_message
		super().__init__(f"{web_service}: {error_code or 'ERROR'} - {message or ''}")


class LyraAPI:
	"""Thin HTTP client over Lyra's REST V4 web services (POST-only RPC, HTTP Basic auth)."""

	def __init__(self, gateway):
		self.gateway: LyraSettings = gateway
		self.base = lyra_base_url(gateway)
		self.auth = HTTPBasicAuth(gateway.get_shop_id(), gateway.get_api_password() or "")

	def post(self, web_service: str, payload: dict | None = None) -> dict:
		url = f"{self.base}{_API_PATH}{web_service}"
		response = make_post_request(url=url, auth=self.auth, json=payload or {})
		return self._unwrap(web_service, response)

	def _unwrap(self, web_service: str, response) -> dict:
		"""Return ``answer`` on success; log and raise on a Lyra error envelope."""
		if not isinstance(response, dict):
			self._raise(web_service, None, _("Unexpected response from Lyra"), response)

		if response.get("status") == "SUCCESS":
			return response.get("answer") or {}

		answer = response.get("answer") or {}
		self._raise(
			web_service,
			answer.get("errorCode"),
			answer.get("errorMessage"),
			response,
			detailed=answer.get("detailedErrorMessage") or answer.get("detailedErrorCode"),
		)

	def _raise(self, web_service, error_code, message, response, detailed=None):
		frappe.log_error(
			title=_("Lyra {0} error").format(web_service),
			message=f"error_code={error_code}\ndetailed={detailed}\nresponse={frappe.as_json(response)}",
		)
		raise LyraAPIError(web_service, error_code, message, detailed)

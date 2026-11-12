# Copyright (c) 2026, Dokos SAS and contributors
# For license information, please see license.txt
# @dokos

from unittest.mock import MagicMock, patch

import frappe
import requests
from frappe.tests.utils import FrappeTestCase

from payments.payment_gateways.doctype.paypal_settings import paypal_settings

REQUESTS_POST = "payments.payment_gateways.doctype.paypal_settings.paypal_api.requests.post"


def _token_response(status=200):
	response = MagicMock()
	response.status_code = status
	response.json.return_value = {"access_token": "TOKEN", "expires_in": 3600}
	if status >= 400:
		response.raise_for_status.side_effect = requests.HTTPError(f"{status} Client Error")
	return response


class TestPayPalSettings(FrappeTestCase):
	"""The settings are checked in memory: the Single is never saved and no PayPal call leaves the test."""

	def _settings(self, **values):
		settings = frappe.get_doc("PayPal Settings")
		for fieldname in ("client_id", "client_secret", "api_username", "api_password", "signature"):
			settings.set(fieldname, None)
		settings.update(values)
		return settings

	def test_rest_only_setup_is_valid(self):
		settings = self._settings(client_id="client", client_secret="secret")
		with (
			patch(REQUESTS_POST, return_value=_token_response()) as post,
			patch.object(paypal_settings.PayPalSettings, "validate_paypal_credentails") as nvp_check,
		):
			settings.validate_credentials()

		post.assert_called_once()
		self.assertTrue(post.call_args.args[0].endswith("/v1/oauth2/token"))
		nvp_check.assert_not_called()

	def test_wrong_rest_credentials_are_refused(self):
		settings = self._settings(client_id="client", client_secret="wrong")
		with patch(REQUESTS_POST, return_value=_token_response(401)):
			self.assertRaises(frappe.ValidationError, settings.validate_credentials)

	def test_unreachable_paypal_is_reported(self):
		settings = self._settings(client_id="client", client_secret="secret")
		with patch(REQUESTS_POST, side_effect=requests.ConnectionError("down")):
			self.assertRaises(frappe.ValidationError, settings.validate_credentials)

	def test_client_id_without_secret_is_refused(self):
		settings = self._settings(client_id="client")
		with patch(REQUESTS_POST) as post:
			self.assertRaises(frappe.ValidationError, settings.validate_credentials)
		post.assert_not_called()

	def test_no_credentials_is_refused(self):
		settings = self._settings()
		with patch(REQUESTS_POST) as post:
			self.assertRaises(frappe.ValidationError, settings.validate_credentials)
		post.assert_not_called()

	def test_nvp_check_runs_only_when_nvp_fields_are_filled(self):
		settings = self._settings(api_username="user", api_password="pwd", signature="sig")
		with (
			patch(REQUESTS_POST) as post,
			patch.object(paypal_settings.PayPalSettings, "validate_paypal_credentails") as nvp_check,
		):
			settings.validate_credentials()

		nvp_check.assert_called_once()
		post.assert_not_called()

	def test_webhook_url_targets_the_paypal_gateway(self):
		url = paypal_settings.get_webhook_url()
		self.assertIn("/api/method/payments.webhooks.handle", url)
		self.assertTrue(url.endswith("?gateway=PayPal"))

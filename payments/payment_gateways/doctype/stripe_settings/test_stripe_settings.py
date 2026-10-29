# Copyright (c) 2018, Frappe Technologies and Contributors
# See license.txt

import frappe

from payments.payment_gateways.doctype.stripe_settings.stripe_data_handler import StripeDataHandler
from payments.tests.utils import PaymentsTestSuite


class TestStripeSettings(PaymentsTestSuite):
	def _settings(self):
		settings = frappe.new_doc("Stripe Settings")
		settings.gateway_name = "_test_extra_keys"
		settings.secret_key = "sk_test_extra_keys"
		settings.publishable_key = "pk_test_extra_keys"
		return settings

	def _payment_request_kwargs(self):
		# Mirrors PaymentRequest.get_payment_url, which includes `payment_gateway` in the
		# payment data for the benefit of other gateways' checkout pages.
		return {
			"amount": 46.8,
			"title": "_Test Company",
			"description": "_Test subscription invoice",
			"reference_doctype": "Payment Request",
			"reference_docname": "_test-pr-0001",
			"payer_email": "john.doe@example.com",
			"payer_name": "John Doe",
			"order_id": "_test-pr-0001",
			"currency": "EUR",
			"payment_key": "_test-payment-key",
			"payment_gateway": "Stripe-_test_extra_keys",
		}

	def test_get_payment_url_generates_signed_token_in_setup_mode(self):
		"""A subscription Payment Request sends a `payment_gateway` key that the strict setup-mode
		validator rejects. Without the fix, token generation raises ExtraKeys and get_payment_url
		silently falls back to the legacy unsigned URL — so assert we still get a signed token."""
		settings = self._settings()
		url = settings.get_payment_url(**self._payment_request_kwargs(), _payment_type="offline")

		self.assertIn("token=", url, msg=f"Expected a tokenized checkout URL, got legacy fallback: {url}")
		decoded = StripeDataHandler.FromController(settings)._decode_from_token(url.split("token=", 1)[1])
		self.assertEqual(decoded["mode"], "setup")

	# Ported from frappe/payments#278. Dokos redirects to the absolute "/payment-failed" path.
	def test_failed_payment_redirect_message_starts_query_string(self):
		controller = frappe.new_doc("Stripe Settings")
		controller.data = frappe._dict(redirect_message="Card declined")
		controller.integration_request = frappe._dict(status="Failed")

		response = controller.finalize_request()

		self.assertEqual(response["redirect_to"], "/payment-failed?redirect_message=Card+declined")

	def test_failed_payment_redirect_message_follows_redirect_to(self):
		controller = frappe.new_doc("Stripe Settings")
		controller.data = frappe._dict(redirect_to="/orders", redirect_message="Card declined")
		controller.integration_request = frappe._dict(status="Failed")

		response = controller.finalize_request()

		self.assertEqual(
			response["redirect_to"],
			"/payment-failed?redirect_to=%2Forders&redirect_message=Card+declined",
		)

	def test_stripe_account_cannot_be_renamed(self):
		"""The name is in the webhook URL registered in Stripe: a rename would break the webhooks."""
		doctype = frappe.get_file_json(
			frappe.get_app_path(
				"payments", "payment_gateways", "doctype", "stripe_settings", "stripe_settings.json"
			)
		)
		self.assertFalse(doctype.get("allow_rename"))

		settings = self._settings()
		with self.assertRaises(frappe.ValidationError):
			settings.before_rename(settings.gateway_name, "_test_renamed")

	def _setup_options(self, **kwargs):
		return self._settings().get_setup_options(
			redirect_urls={"cancel": "/payment-cancel"},
			metadata={"reference_doctype": "Payment Request", "reference_name": "_test-pr-0001"},
			**kwargs,
		)

	def test_setup_options_tell_the_customer_about_future_usage(self):
		options = self._setup_options(customer="cus_test", also_setup_future_usage=True)

		self.assertEqual(options["mode"], "setup")
		self.assertIn("submit", options.get("custom_text", {}))

	def test_setup_options_without_future_usage_add_no_text(self):
		options = self._setup_options(customer="cus_test")

		self.assertEqual(options["mode"], "setup")
		self.assertNotIn("custom_text", options)

	def test_setup_options_require_a_customer_for_future_usage(self):
		with self.assertRaises(ValueError):
			self._setup_options(customer=None, also_setup_future_usage=True)

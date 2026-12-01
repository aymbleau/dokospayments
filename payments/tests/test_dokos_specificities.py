# Copyright (c) 2026, Dokos SAS and Contributors
# License: GNU General Public License v3. See license.txt
"""Regression guard for Dokos-specific (``@dokos`` / ``@lne``) customizations in payments.

This module asserts the *behaviour* of fork customizations directly, so a future
upstream port or refactor cannot drop them again without a red test.

Coverage catalog — every identified specificity and where it is guarded.
"HERE" = a test in this module; otherwise the existing test file that exercises it,
or "inline // @dokos in <path>" for JS/Vue/HTML behaviour that has no Python test.

Braintree checkout (templates/pages/braintree_checkout.*, templates/includes/braintree_checkout.js)
- Client SDK (braintree-web v3) with SRI, no Drop-In             -> HERE (TestDokosBraintreeCheckout)
- 3D Secure 2 with the billing address; accept only if the
  liability shifted or could shift (origin 336e373)              -> HERE (TestDokosBraintreeCheckout)
- PayPal in vault flow, only when enabled on the merchant        -> HERE (TestDokosBraintreeCheckout)
- Required billing fields gate the submit button                 -> inline // @dokos in templates/includes/braintree_checkout.js
- v2 page rendered from the Payment Session Log (?psl=)          -> test_braintree_controller.py
                                                                    (test_return_page_context_comes_from_the_session)
- v1 and v2 payment endpoints and customer data                  -> HERE (TestDokosCheckoutEndpoints)

Stripe (payment_gateways/doctype/stripe_settings) — a dokos rewrite, not upstream's controller
- get_payment_intent_status maps an intent to Paid/Failed/Pending
  (called by stripe_controller.py and the v1 return page)        -> HERE (TestDokosStripeSettings)
- register_customer saves the Stripe customer and payment method
  on the Customer (webhooks, www/me.py)                          -> HERE (TestDokosStripeSettings)
- finalize_request is inherited from PaymentGatewayController;
  redirect_message opens the query string when it is first
  (frappe/payments#278, ported into payments/utils/utils.py)     -> HERE (TestDokosStripeSettings)
- payment intents and payment-method updates                     -> HERE (TestDokosCheckoutEndpoints)

Payment Web Form (overrides/payment_webform.py) — dispatched by Dodock's own accept()
- No accept() override: Dodock binds the doctype and calls
  webform_validate_doc / webform_accept_doc (upstream #308)     -> overrides/test_payment_webform.py
- validate_payment runs once, after the core submission checks   -> overrides/test_payment_webform.py
- get_payment_gateway_url: offline payments get a URL, payment
  type, currency field and payer come from the document           -> HERE (TestDokosPaymentWebForm)

Ported gateway account model
- Fork hooks, fields, helpers and migrations survive the port       -> HERE (TestDokosGatewayPort)

Mpesa (payment_gateways/doctype/mpesa_settings)
- STK callback re-queried with the STK Push Query API, also when
  the callback url token is valid (origin 9422beb)               -> test_mpesa_settings.py
                                                                    (test_forged_callback_rejected_when_query_unconfirmed)
"""

from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase


def _read_template(relative_path):
	return Path(frappe.get_app_path("payments", "templates", relative_path)).read_text()


class TestDokosStripeSettings(FrappeTestCase):
	"""@dokos: an upstream port of Stripe Settings must not replace the dokos controller."""

	def test_payment_intent_status_maps_to_the_payment_state(self):
		settings = frappe.new_doc("Stripe Settings")
		self.assertEqual(settings.get_payment_intent_status({"status": "succeeded"}), "Paid")
		self.assertEqual(settings.get_payment_intent_status({"status": "canceled"}), "Failed")
		self.assertEqual(settings.get_payment_intent_status({"status": "processing"}), "Pending")

	def test_customer_registration_is_kept(self):
		settings = frappe.new_doc("Stripe Settings")
		self.assertTrue(callable(getattr(settings, "register_customer", None)))

	def test_finalize_request_is_the_shared_one(self):
		from payments.utils.utils import PaymentGatewayController

		settings = frappe.new_doc("Stripe Settings")
		self.assertIs(type(settings).finalize_request, PaymentGatewayController.finalize_request)
		settings.data = frappe._dict(redirect_message="Card declined")
		settings.integration_request = frappe._dict(status="Failed")
		self.assertEqual(
			settings.finalize_request()["redirect_to"], "/payment-failed?redirect_message=Card+declined"
		)


class TestDokosBraintreeCheckout(FrappeTestCase):
	"""@dokos: the Braintree checkout keeps 3D Secure 2 and the PayPal vault flow on the Client SDK."""

	def test_page_loads_the_client_sdk_components_with_integrity(self):
		html = _read_template("pages/braintree_checkout.html")
		self.assertNotIn("dropin", html)
		for component in ("client", "hosted-fields", "three-d-secure", "paypal-checkout"):
			self.assertIn(f'"{component}": "sha384-', html)

	def test_card_is_verified_with_3d_secure_and_the_billing_address(self):
		js = _read_template("includes/braintree_checkout.js")
		self.assertIn("threeDSecure.verifyCard(", js)
		self.assertIn("billingAddress:", js)
		self.assertIn("if (payload.liabilityShifted || payload.liabilityShiftPossible)", js)

	def test_paypal_uses_the_vault_flow_when_enabled(self):
		js = _read_template("includes/braintree_checkout.js")
		self.assertIn("gatewayConfiguration.paypalEnabled", js)
		self.assertIn("createPayment({ flow: 'vault' })", js)


class TestDokosCheckoutEndpoints(FrappeTestCase):
	"""@dokos: checkout endpoints retain the fork's session and intent flows."""

	def test_braintree_legacy_endpoint_uses_reference_from_data(self):
		from payments.templates.pages import braintree_checkout as checkout

		with patch.object(checkout, "get_gateway_controller", return_value="gateway") as gateway:
			with patch.object(checkout.frappe, "get_doc") as get_doc:
				checkout.make_payment("nonce", '{"reference_doctype":"Order","reference_docname":"ORD-1"}')
		gateway.assert_called_once_with("Order", "ORD-1")
		get_doc.return_value.create_payment_request.assert_called_once_with(
			{"reference_doctype": "Order", "reference_docname": "ORD-1", "payload_nonce": "nonce"}
		)

	def test_braintree_session_and_customer_helpers_exist(self):
		from payments.templates.pages import braintree_checkout as checkout

		for name in ("set_v2_context", "make_payment_v2", "get_customer_data"):
			self.assertTrue(callable(getattr(checkout, name, None)), name)

	def test_stripe_intent_and_payment_method_helpers_exist(self):
		from payments.templates.pages import stripe_checkout as checkout

		for name in ("make_payment_intent", "_update_payment_method"):
			self.assertTrue(callable(getattr(checkout, name, None)), name)


class TestDokosPaymentWebForm(FrappeTestCase):
	"""@dokos: the payment page request keeps the fork's payment types and document fields."""

	def get_payment_details(self, **web_form_values):
		from payments.overrides.payment_webform import PaymentWebForm

		web_form = PaymentWebForm(
			{"doctype": "Web Form", "accept_payment": 1, "payment_gateway": "Gateway", **web_form_values}
		)
		doc = frappe._dict(
			doctype="Event",
			name="EV-0001",
			email="payer@example.com",
			full_name="Jane Payer",
			paid_amount=25,
			paid_currency="USD",
		)
		controller = frappe._dict(get_payment_url=lambda **details: details)
		with patch(
			"payments.overrides.payment_webform.get_payment_gateway_controller", return_value=controller
		):
			return web_form.get_payment_gateway_url(doc)

	def test_automatic_payments_get_a_payment_url(self):
		details = self.get_payment_details(payment_type="Automatic payments")
		self.assertEqual(details["_payment_type"], "offline")
		self.assertIsNone(details["amount"])

	def test_amount_currency_and_payer_come_from_the_document(self):
		details = self.get_payment_details(
			amount_based_on_field=1,
			amount_field="paid_amount",
			currency_based_on_field=1,
			currency_field="paid_currency",
			currency="EUR",
		)
		self.assertEqual(details["_payment_type"], "immediate")
		self.assertEqual(details["amount"], 25)
		self.assertEqual(details["currency"], "USD")
		self.assertEqual(details["payer_email"], "payer@example.com")
		self.assertEqual(details["payer_name"], "Jane Payer")


class TestDokosGatewayPort(TestCase):
	"""@dokos: preserve payment infrastructure alongside the gateway account port."""

	def test_gateway_helpers_and_subscription_validation_survive(self):
		from payments.utils import erpnext_app_import_guard
		from payments.utils import utils
		from payments.payments.doctype.payment_gateway.payment_gateway import PaymentGateway

		self.assertTrue(callable(erpnext_app_import_guard))
		for name in ("can_make_immediate_payment", "update_payment_request_status",
			"update_payment_requests_statuses", "alert_on_stale_immediate_payments",
			"after_app_uninstall", "safe_redirect_url"):
			self.assertTrue(callable(getattr(utils, name)))
		self.assertTrue(callable(PaymentGateway.validate_subscription_plan))
		self.assertEqual(utils.safe_redirect_url("https://example.com"), "/")

	def test_hooks_keep_fork_and_upstream_fields(self):
		from payments.utils import utils

		with patch.object(utils, "make_custom_fields") as fork_fields, patch.object(
			utils, "make_payments_erpnext_custom_fields"
		) as upstream_fields:
			utils.after_migrate()
			fork_fields.assert_called_once()
			upstream_fields.assert_called_once()

	def test_gateway_disabled_field_and_patch_manifest(self):
		import json

		root = Path(__file__).resolve().parents[1]
		meta = json.loads((root / "payments/doctype/payment_gateway/payment_gateway.json").read_text())
		self.assertIn("disabled", {field["fieldname"] for field in meta["fields"]})
		patches = (root / "patches.txt").read_text()
		for patch_name in ("update_stripe_webhooks", "cancel_duplicate_payment_entries",
			"fix_stancer_fees", "migrate_payment_sessions_to_psl", "fix_paypal_gateway_settings",
			"schedule_failed_booking_retries", "migrate_payment_gateway_related_data"):
			self.assertIn(patch_name, patches)

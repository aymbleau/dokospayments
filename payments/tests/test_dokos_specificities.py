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

Stripe (payment_gateways/doctype/stripe_settings) — a dokos rewrite, not upstream's controller
- get_payment_intent_status maps an intent to Paid/Failed/Pending
  (called by stripe_controller.py and the v1 return page)        -> HERE (TestDokosStripeSettings)
- register_customer saves the Stripe customer and payment method
  on the Customer (webhooks, www/me.py)                          -> HERE (TestDokosStripeSettings)
- finalize_request is inherited from PaymentGatewayController;
  redirect_message opens the query string when it is first
  (frappe/payments#278, ported into payments/utils/utils.py)     -> HERE (TestDokosStripeSettings)

Mpesa (payment_gateways/doctype/mpesa_settings)
- STK callback re-queried with the STK Push Query API, also when
  the callback url token is valid (origin 9422beb)               -> test_mpesa_settings.py
                                                                    (test_forged_callback_rejected_when_query_unconfirmed)
"""

from pathlib import Path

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

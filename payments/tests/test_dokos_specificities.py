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

Mpesa (payment_gateways/doctype/mpesa_settings)
- STK callback re-queried with the STK Push Query on top of the
  upstream callback token (origin 5dfb1ed)                       -> HERE (TestDokosMpesaCallback)
                                                                    + test_mpesa_settings.test_forged_callback_rejected_when_query_unconfirmed
"""

import ast
import inspect
from pathlib import Path

import frappe
from frappe.tests.utils import FrappeTestCase


def _read_template(relative_path):
	return Path(frappe.get_app_path("payments", "templates", relative_path)).read_text()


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


class TestDokosMpesaCallback(FrappeTestCase):
	"""@dokos: an Mpesa STK callback is confirmed with Safaricom even when its callback token is valid."""

	def test_verify_transaction_checks_the_token_and_queries_safaricom(self):
		from payments.payment_gateways.doctype.mpesa_settings.mpesa_settings import verify_transaction

		source = inspect.getsource(verify_transaction)
		self.assertIn("validate_callback_token(", source)
		self.assertIn("confirm_stk_payment(", source)

	def test_query_guard_test_is_not_shadowed(self):
		# a port once renamed this test into a duplicate name, so another method shadowed it silently
		test_file = Path(
			frappe.get_app_path(
				"payments", "payment_gateways", "doctype", "mpesa_settings", "test_mpesa_settings.py"
			)
		)
		tree = ast.parse(test_file.read_text())
		test_class = next(
			node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "TestMpesaSettings"
		)
		names = [node.name for node in test_class.body if isinstance(node, ast.FunctionDef)]
		self.assertIn("test_forged_callback_rejected_when_query_unconfirmed", names)
		self.assertEqual(len(names), len(set(names)), "duplicate test method names shadow each other")

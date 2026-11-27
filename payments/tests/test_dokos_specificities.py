# Copyright (c) 2026, Dokos SAS and Contributors
# License: GNU General Public License v3. See license.txt
"""Regression guard for Dokos-specific (``@dokos`` / ``@lne``) customizations in payments.

This module asserts the *behaviour* of fork customizations directly, so a future
upstream port or refactor cannot drop them again without a red test.

Coverage catalog — every identified specificity and where it is guarded.
"HERE" = a test in this module; otherwise the existing test file that exercises it,
or "inline // @dokos in <path>" for JS/Vue/HTML behaviour that has no Python test.

Release versioning (payments/__init__.py)
- __version__ follows the dokos release line (3.x), set by the
  dokos release bot; an upstream "set version to 16.0.0" port
  must not overwrite it (frappe/payments#299)                    -> HERE (TestDokosReleaseVersion)

Braintree checkout (templates/pages/braintree_checkout.*, templates/includes/braintree_checkout.js)
- Client SDK (braintree-web v3) with SRI, no Drop-In             -> HERE (TestDokosBraintreeCheckout)
- 3D Secure 2 with the billing address; accept only if the
  liability shifted or could shift (origin 336e373)              -> HERE (TestDokosBraintreeCheckout)
- PayPal in vault flow, only when enabled on the merchant        -> HERE (TestDokosBraintreeCheckout)
- Required billing fields gate the submit button                 -> inline // @dokos in templates/includes/braintree_checkout.js

Stripe (payment_gateways/doctype/stripe_settings) — a dokos rewrite, not upstream's controller
- on_payment_success sends a still-processing (Pending) intent to
  the success page without recursing (origin d7f6f39)            -> HERE (TestDokosStripeSettings)
- get_payment_intent_from_reference / get_payment_intent_status /
  register_customer kept (return page, stripe_controller.py)     -> HERE (TestDokosStripeSettings)
- finalize_request is inherited from PaymentGatewayController;
  redirect_to joins with "&" when the url has a query string
  (frappe/payments#284, ported into payments/utils/utils.py)     -> HERE (TestDokosStripeSettings)
- redirect_message opens the query string when it is first
  (frappe/payments#278, ported into payments/utils/utils.py)     -> HERE (TestDokosStripeSettings)

Mpesa (payment_gateways/doctype/mpesa_settings)
- STK callback re-queried with the STK Push Query on top of the
  upstream callback token (origin 5dfb1ed)                       -> HERE (TestDokosMpesaCallback)
                                                                    + test_mpesa_settings.test_forged_callback_rejected_when_query_unconfirmed

Payment Web Form (overrides/payment_webform.py) — Dodock's Web Form accept() calls the
webform_validate_doc / webform_accept_doc hooks; payments has no accept() wrapper
- Payment is checked in webform_validate_doc, once, after the
  core validate_submission (frappe/payments#313 port)            -> HERE (TestDokosPaymentWebForm)
- get_payment_gateway_url sends _payment_type, the payer from
  the document, the currency field, and a URL for the
  "Automatic payments" (offline) type too                        -> HERE (TestDokosPaymentWebForm)
- payments.overrides.payment_webform defines no accept()
  (the payments accept hook stays off in hooks.py)               -> HERE (TestDokosPaymentWebForm)
"""

import ast
import inspect
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase


def _read_template(relative_path):
	return Path(frappe.get_app_path("payments", "templates", relative_path)).read_text()


class TestDokosReleaseVersion(FrappeTestCase):
	"""@dokos: the app version comes from the dokos release bot, not from upstream version commits."""

	def test_version_stays_on_the_dokos_release_line(self):
		import payments

		major = int(payments.__version__.split(".")[0])
		# upstream payments is numbered after Frappe (16.x); dokos payments is on its own 3.x line
		self.assertLess(major, 15, f"upstream version {payments.__version__} overwrote the dokos one")


class TestDokosStripeSettings(FrappeTestCase):
	"""@dokos: an upstream port of Stripe Settings must not replace the dokos controller."""

	def test_controller_methods_are_kept(self):
		settings = frappe.new_doc("Stripe Settings")
		for method in ("get_payment_intent_from_reference", "get_payment_intent_status", "register_customer"):
			self.assertTrue(callable(getattr(settings, method, None)), method)
		self.assertEqual(settings.get_payment_intent_status({"status": "succeeded"}), "Paid")

	def test_pending_return_goes_to_the_success_page(self):
		settings = frappe.new_doc("Stripe Settings")
		settings.redirect_url, settings.failure_redirect_url = "/paid", "/failed"
		payment_request = frappe._dict(status="Requested", transaction_reference="pi_test", customer=None)
		with (
			patch("frappe.get_doc", return_value=payment_request),
			patch.object(
				settings,
				"get_payment_intent_from_reference",
				return_value={"id": "pi_test", "status": "processing"},
			),
			self.assertRaises(frappe.Redirect),
		):
			settings.on_payment_success("Payment Request", "_test-pr")
		self.assertEqual(frappe.local.flags.redirect_location, "/paid")

	def test_redirect_to_joins_an_existing_query_string(self):
		from payments.utils.utils import PaymentGatewayController

		settings = frappe.new_doc("Stripe Settings")
		self.assertIs(type(settings).finalize_request, PaymentGatewayController.finalize_request)
		settings.redirect_url = "/thanks?ref=1"
		settings.data = frappe._dict(redirect_to="/orders")
		settings.flags.status_changed_to = "Completed"
		settings.reference_document = SimpleNamespace(run_method=lambda *args: None)
		settings.integration_request = frappe._dict(status="Completed")
		self.assertEqual(settings.finalize_request()["redirect_to"], "/thanks?ref=1&redirect_to=%2Forders")

	def test_redirect_message_opens_the_query_string(self):
		settings = frappe.new_doc("Stripe Settings")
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


class TestDokosPaymentWebForm(FrappeTestCase):
	"""@dokos: Web Form payments go through the Dodock webform_* hooks, not an accept() wrapper."""

	def _web_form(self, payment_type):
		from payments.overrides.payment_webform import PaymentWebForm

		return PaymentWebForm(
			{
				"doctype": "Web Form",
				"accept_payment": 1,
				"payment_type": payment_type,
				"payment_gateway": "_Test Gateway",
				"amount_based_on_field": 1,
				"amount_field": "grand_total",
				"currency_based_on_field": 1,
				"currency_field": "currency",
				"currency": "USD",
				"route": "pay-form",
			}
		)

	def _payment_details(self, payment_type):
		doc = frappe._dict(
			doctype="Event",
			name="EV-0001",
			grand_total=12,
			currency="EUR",
			email="payer@example.com",
			full_name="Payer Name",
		)
		controller = SimpleNamespace(get_payment_url=lambda **kwargs: kwargs)
		with patch(
			"payments.overrides.payment_webform.get_payment_gateway_controller", return_value=controller
		):
			return self._web_form(payment_type).get_payment_gateway_url(doc)

	def test_payment_details_keep_the_dokos_fields(self):
		details = self._payment_details("Immediate payment")
		self.assertEqual(details["_payment_type"], "immediate")
		self.assertEqual(details["currency"], "EUR")
		self.assertEqual(details["payer_email"], "payer@example.com")
		self.assertEqual(details["payer_name"], "Payer Name")

	def test_automatic_payments_type_still_gets_a_payment_url(self):
		details = self._payment_details("Automatic payments")
		self.assertIsInstance(details, dict)
		self.assertEqual(details["_payment_type"], "offline")

	def test_payment_is_validated_once(self):
		doc = SimpleNamespace(doctype="Event", paid=0, flags=frappe._dict(), run_method=MagicMock())
		web_form = self._web_form("Immediate payment")
		web_form.flags.uploaded_fields = set()
		with patch("frappe.get_meta", return_value=SimpleNamespace(has_field=lambda fieldname: False)):
			web_form.webform_validate_doc(doc)
		doc.run_method.assert_called_once_with("validate_payment")

	def test_no_accept_wrapper(self):
		from payments.overrides import payment_webform

		self.assertFalse(hasattr(payment_webform, "accept"))

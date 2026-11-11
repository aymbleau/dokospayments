# Copyright (c) 2026, Dokos SAS and contributors
# For license information, please see license.txt

"""Stripe Checkout on the v2 stack: booking, late payments and saving the card for renewals."""

from unittest.mock import MagicMock, patch

import frappe
import stripe
from frappe.tests.utils import FrappeTestCase

from payments.controllers import PaymentController
from payments.payment_gateways.doctype.stripe_settings import stripe_controller as controller_module
from payments.payment_gateways.doctype.stripe_settings.stripe_controller import StripeController
from payments.templates.pages.payment_return import _v2_return
from payments.tests.utils import settlement_in_transaction
from payments.types import SessionStates, TxData

GATEWAY = "_Test Stripe Checkout V2"


def _succeeded(psl, **payment_intent):
	return {
		"id": f"evt_{frappe.generate_hash(length=8)}",
		"type": "payment_intent.succeeded",
		"data": {"object": {"id": "pi_1", "metadata": {"psl": psl.correlation_id}, **payment_intent}},
	}


class TestStripeCheckout(FrappeTestCase):
	def setUp(self):
		if not frappe.db.exists("Payment Gateway", GATEWAY):
			frappe.get_doc(
				{"doctype": "Payment Gateway", "gateway": GATEWAY, "gateway_settings": "Stripe Settings"}
			).insert(ignore_permissions=True)

	def tearDown(self):
		frappe.db.rollback()

	def _psl(self, *states, **fields):
		psl = frappe.new_doc("Payment Session Log")
		psl.payment_gateway = GATEWAY
		psl.update(fields)
		psl.flags.skip_attempt_guards = True
		psl.flags.ignore_links = True
		psl.insert(ignore_permissions=True)
		for state in states:
			psl.transition(state)
		return psl

	def _settings(self):
		settings = frappe.new_doc("Stripe Settings")
		settings.configure_stripe = MagicMock()
		return settings

	# ---- #47: booking a Checkout payment -------------------------------------------------------
	def test_customer_of_a_checkout_session_is_read_from_the_session(self):
		"""Booking a v2 payment registers the customer under the Checkout Session id (cs_…). Asking
		PaymentIntent.retrieve for it answered a 404, which failed the whole booking."""
		settings = self._settings()
		with (
			patch.object(stripe.checkout.Session, "retrieve", return_value={"customer": "cus_1"}) as session,
			patch.object(stripe.PaymentIntent, "retrieve") as payment_intent,
		):
			self.assertEqual(settings.get_customer_id("cs_test_1"), "cus_1")

		session.assert_called_once_with("cs_test_1")
		payment_intent.assert_not_called()

	def test_customer_of_a_guest_checkout_falls_back_to_its_payment_intent(self):
		settings = self._settings()
		with (
			patch.object(
				stripe.checkout.Session, "retrieve", return_value={"customer": None, "payment_intent": "pi_1"}
			),
			patch.object(stripe.PaymentIntent, "retrieve", return_value={"customer": None}) as payment_intent,
		):
			self.assertIsNone(settings.get_customer_id("cs_test_1"))

		payment_intent.assert_called_once_with("pi_1")

	def test_a_customer_lookup_that_fails_does_not_stop_the_booking(self):
		settings = self._settings()
		error = stripe.error.InvalidRequestError("No such payment_intent: 'cs_test_1'", None)
		with (
			patch.object(stripe.checkout.Session, "retrieve", side_effect=error),
			patch("frappe.log_error") as log_error,
		):
			self.assertIsNone(settings.get_customer_id("cs_test_1"))
		log_error.assert_called_once()

	def test_customer_of_a_payment_intent_is_unchanged(self):
		settings = self._settings()
		with patch.object(stripe.PaymentIntent, "retrieve", return_value={"customer": "cus_2"}):
			self.assertEqual(settings.get_customer_id("pi_test_1"), "cus_2")

	# ---- #49 / #50: a payment on an attempt we closed ------------------------------------------
	def test_a_payment_after_a_declined_card_is_booked(self):
		"""Stripe keeps the Checkout page open after a decline: the payer's next card can succeed."""
		psl = self._psl(SessionStates.INITIATED, gateway_reference="cs_test_1")
		controller = StripeController(GATEWAY, settings=None)
		declined = {
			"id": "evt_declined",
			"type": "payment_intent.payment_failed",
			"data": {"object": {"id": "pi_1", "metadata": {"psl": psl.correlation_id}}},
		}

		with (
			settlement_in_transaction(),
			patch.object(controller, "_reference_document", return_value=None),
			patch.object(controller, "_book_payment") as book,
		):
			controller.process_response(psl, declined, "webhook")
			self.assertEqual(psl.status, SessionStates.FAILED.value)
			result = controller.process_response(psl, _succeeded(psl), "webhook")

		self.assertEqual(psl.status, SessionStates.PAID.value)
		self.assertTrue(result.changed)
		book.assert_called_once()

	def test_a_payment_on_an_abandoned_session_is_booked(self):
		"""The sweep abandons a session after 30 minutes, but the e-mailed link still pays it."""
		for closed in (SessionStates.ABANDONED, SessionStates.ERROR):
			psl = self._psl(SessionStates.INITIATED, closed, gateway_reference="cs_test_1")
			controller = StripeController(GATEWAY, settings=None)

			with (
				settlement_in_transaction(),
				patch.object(controller, "_book_payment") as book,
			):
				controller.process_response(psl, _succeeded(psl), "webhook")

			self.assertEqual(psl.status, SessionStates.PAID.value, closed)
			book.assert_called_once()

	def test_the_return_page_polls_a_session_we_closed(self):
		"""A payer coming back from paying an abandoned session must not be told they cancelled."""
		psl = self._psl(SessionStates.INITIATED, SessionStates.ABANDONED)
		controller = MagicMock()
		controller.reconcile.side_effect = lambda session, source: session.transition(
			SessionStates.PAID, source=source
		)

		with patch.object(PaymentController, "for_gateway", return_value=controller):
			with self.assertRaises(frappe.Redirect):
				_v2_return(psl.correlation_id)

		controller.reconcile.assert_called_once()
		self.assertEqual(frappe.local.flags.redirect_location, "/payment-success")

	# ---- #52: saving the card for the renewals -------------------------------------------------
	def _initiate(self, payer):
		settings = MagicMock()
		settings.stripe.checkout.Session.create.return_value = {"id": "cs_test_1", "url": "https://x"}
		settings.get.return_value = None
		settings.get_future_usage_options.return_value = {"custom_text": {"submit": {"message": "x"}}}
		controller = StripeController(GATEWAY, settings=settings)
		tx = TxData(
			amount=50.0, currency="EUR", reference_doctype="Payment Request", reference_docname="PR-1"
		)

		customer_api = MagicMock()
		customer_api.get_or_create.return_value = "cus_1"
		with (
			patch.object(controller_module, "_subscription_payer", return_value=payer),
			patch(
				"payments.payment_gateways.doctype.stripe_settings.api.StripeCustomer",
				return_value=customer_api,
			),
		):
			controller._initiate(self._psl(), tx)

		return settings.stripe.checkout.Session.create.call_args.kwargs, customer_api

	def test_a_subscription_checkout_saves_the_card_on_the_customer(self):
		kwargs, customer_api = self._initiate(payer="_Test Customer")

		self.assertEqual(kwargs["customer"], "cus_1")
		self.assertEqual(kwargs["payment_intent_data"]["setup_future_usage"], "off_session")
		self.assertIn("custom_text", kwargs)
		customer_api.get_or_create.assert_called_once_with("_Test Customer")
		customer_api.register.assert_called_once_with("cus_1", "_Test Customer")

	def test_a_one_off_checkout_stays_a_guest_checkout(self):
		kwargs, customer_api = self._initiate(payer=None)

		self.assertNotIn("customer", kwargs)
		self.assertNotIn("setup_future_usage", kwargs["payment_intent_data"])
		customer_api.get_or_create.assert_not_called()

	def test_a_failure_to_create_the_customer_does_not_block_the_payment(self):
		settings = MagicMock()
		settings.stripe.checkout.Session.create.return_value = {"id": "cs_test_1", "url": "https://x"}
		settings.get.return_value = None
		controller = StripeController(GATEWAY, settings=settings)
		tx = TxData(
			amount=50.0, currency="EUR", reference_doctype="Payment Request", reference_docname="PR-1"
		)

		with (
			patch.object(controller_module, "_subscription_payer", return_value="_Test Customer"),
			patch(
				"payments.payment_gateways.doctype.stripe_settings.api.StripeCustomer",
				side_effect=Exception("Stripe is down"),
			),
			patch("frappe.log_error"),
		):
			payload = controller._initiate(self._psl(), tx)

		self.assertEqual(payload.gateway_reference, "cs_test_1")
		self.assertNotIn("customer", settings.stripe.checkout.Session.create.call_args.kwargs)

	def test_the_saved_card_becomes_the_default_for_the_renewals(self):
		"""Checkout attaches the card but does not make it the default, and without a default the
		renewal is never charged automatically."""
		settings = MagicMock()
		controller = StripeController(GATEWAY, settings=settings)
		psl = self._psl(reference_doctype="Payment Request", reference_docname="PR-1")
		payment_intent = {
			"setup_future_usage": "off_session",
			"customer": "cus_1",
			"payment_method": "pm_1",
		}

		customer_api, payment_method_api = MagicMock(), MagicMock()
		payment_method_api.retrieve.return_value = {"id": "pm_1", "type": "card"}
		with (
			patch.object(controller_module, "_subscription_payer", return_value="_Test Customer"),
			patch(
				"payments.payment_gateways.doctype.stripe_settings.api.StripeCustomer",
				return_value=customer_api,
			),
			patch(
				"payments.payment_gateways.doctype.stripe_settings.api.StripePaymentMethod",
				return_value=payment_method_api,
			),
		):
			controller._save_card_for_renewals(psl, payment_intent)
			controller._save_card_for_renewals(psl, {**payment_intent, "setup_future_usage": None})

		customer_api.update_default_payment_method.assert_called_once_with("cus_1", "pm_1")
		settings.register_customer.assert_called_once_with("cus_1", "card", "pm_1", "_Test Customer")

	def test_a_paid_poll_saves_the_card_too(self):
		settings = MagicMock()
		payment_intent = {"status": "succeeded", "setup_future_usage": "off_session"}
		settings.get_processed_payment_intent.return_value = payment_intent
		settings.get_payment_intent_status.return_value = "Paid"
		controller = StripeController(GATEWAY, settings=settings)
		psl = self._psl(gateway_reference="cs_test_1")

		with patch.object(controller, "_save_card_for_renewals") as save_card:
			state, _payload = controller._fetch_remote_state(psl)

		self.assertEqual(state, SessionStates.PAID)
		save_card.assert_called_once_with(psl, payment_intent)

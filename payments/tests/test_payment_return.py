# Copyright (c) 2026, Dokos SAS and contributors
# For license information, please see license.txt

from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from payments.controllers import PaymentController
from payments.templates.pages.payment_return import _v2_return
from payments.types import SessionStates

TEST_GATEWAY = "_Test Return Gateway"


class TestPaymentReturnRouting(FrappeTestCase):
	"""Where the payer lands after a gateway sends them back, per authoritative session state."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not frappe.db.exists("Payment Gateway", TEST_GATEWAY):
			frappe.get_doc(
				{
					"doctype": "Payment Gateway",
					"gateway": TEST_GATEWAY,
					"gateway_settings": "Razorpay Settings",
				}
			).insert(ignore_permissions=True)

	def setUp(self):
		frappe.db.delete("Payment Session Log Line")
		frappe.db.delete("Payment Session Log")

	def _landing_page_for(self, *states: SessionStates, poll_fails: bool = False) -> str:
		"""Drive a session through ``states`` — the state machine only moves forward — then route it."""
		psl = frappe.new_doc("Payment Session Log")
		psl.payment_gateway = TEST_GATEWAY
		psl.insert(ignore_permissions=True)
		for state in states:
			self.assertTrue(psl.transition(state), f"{state} is not reachable from {psl.status}")

		# The poll is the gateway's business and has its own tests; what is under test is the routing
		# it feeds, so the session's state is set up front and left alone.
		controller = MagicMock()
		if poll_fails:
			controller.reconcile.side_effect = Exception("the gateway is unreachable")

		frappe.local.flags.redirect_location = None
		with patch.object(PaymentController, "for_gateway", return_value=controller):
			with self.assertRaises(frappe.Redirect):
				_v2_return(psl.correlation_id)
		return frappe.local.flags.redirect_location

	def test_a_payer_who_never_paid_is_not_told_a_payment_is_being_confirmed(self):
		"""The gateway's "cancel and return to shop" button lands here with the session untouched.

		Lyra's payment order has a single returnUrl, so a cancel and a payment come back the same way
		and only the session state tells them apart. Reading "not terminal" as "still confirming" told
		a payer who had not even entered their card that we had received their payment.
		"""
		self.assertEqual(self._landing_page_for(SessionStates.STARTED), "/payment-cancel")
		self.assertEqual(self._landing_page_for(SessionStates.ABANDONED), "/payment-cancel")

	def test_a_payment_still_confirming_keeps_its_own_page(self):
		self.assertEqual(self._landing_page_for(SessionStates.PROCESSING), "/payment-processing")

	def test_a_poll_that_could_not_be_completed_never_claims_a_cancellation(self):
		"""Not knowing is not evidence that nothing was paid.

		A payer told "cancelled" retries, and starting a new attempt abandons the one that may have
		taken the money — Abandoned being terminal, whatever settles it could then never be booked.
		"""
		self.assertEqual(
			self._landing_page_for(SessionStates.STARTED, poll_fails=True), "/payment-processing"
		)

	def test_settled_and_refused_payments_are_unchanged(self):
		self.assertEqual(self._landing_page_for(SessionStates.PAID), "/payment-success")
		self.assertEqual(self._landing_page_for(SessionStates.FAILED), "/payment-failed")
		self.assertEqual(self._landing_page_for(SessionStates.ERROR), "/payment-failed")

	def test_a_refunded_payment_is_never_reported_as_a_cancellation(self):
		"""Partially Refunded is not a terminal state, so it falls past the failure branches."""
		self.assertEqual(
			self._landing_page_for(SessionStates.PAID, SessionStates.PARTIALLY_REFUNDED),
			"/payment-success",
		)

	def test_an_unknown_session_fails_rather_than_redirects_anywhere_useful(self):
		frappe.local.flags.redirect_location = None
		with self.assertRaises(frappe.Redirect):
			_v2_return("no-such-correlation-id")
		self.assertEqual(frappe.local.flags.redirect_location, "/payment-failed")

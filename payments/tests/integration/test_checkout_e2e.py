# Copyright (c) 2026, Dokos SAS and Contributors
# License: GNU General Public License v3. See license.txt

"""Checkout initiation over real HTTP, for every v2 gateway.

The first two rows of the matrix, and the proof that the harness works: each gateway's `_initiate`
runs its real SDK against the Microcks mock, and the Payment Session Log walks
``Created -> Initiated -> Started`` on the strength of what actually came back over the wire.

If the seam, a mock spec, or an SDK's URL assembly is wrong, these fail — which is the point.
"""

import frappe

from payments.tests.integration.base import GATEWAY_FIXTURES, MicrocksPaymentTestCase
from payments.types import FlowType, SessionStates


class TestCheckoutE2E(MicrocksPaymentTestCase):
	def test_initiate_reaches_the_gateway_and_records_what_came_back(self):
		"""`initiate` -> real HTTP -> Initiated, with the gateway's own reference persisted."""
		for key in GATEWAY_FIXTURES:
			with self.subTest(gateway=key):
				_controller, psl = self.initiate(key)

				self.assertEqual(psl.status, SessionStates.INITIATED.value)
				self.assertFalse(psl.terminal)

				if key == "Braintree":
					# Braintree collects the card client-side with its Client SDK (Hosted Fields), so `_initiate` makes
					# no remote call at all: there is no payload to persist and nothing to reference
					# yet. The charge — and the gateway reference — only happen on return, in
					# process_sale. Its checkout URL is recomputed by `_start` (see the next test).
					self.assertFalse(frappe.parse_json(psl.initiation_payload or "{}"))
					self.assertFalse(psl.gateway_reference)
					continue

				payload = frappe.parse_json(psl.initiation_payload or "{}")
				self.assertTrue(payload, f"{key}: no initiation payload was persisted")
				self.assertTrue(
					psl.gateway_reference,
					f"{key}: the gateway returned no reference to store",
				)

	def test_get_payment_url_starts_the_session(self):
		"""`get_payment_url` -> Started, and hands back somewhere to send the payer."""
		from payments.controllers import PaymentController

		for key in GATEWAY_FIXTURES:
			with self.subTest(gateway=key):
				_controller, psl = self.initiate(key)

				url = PaymentController.get_payment_url(psl.name)

				psl.reload()
				self.assertEqual(psl.status, SessionStates.STARTED.value)
				self.assertTrue(url, f"{key}: no checkout URL was returned")
				self.assertTrue(url.startswith("http"), f"{key}: not an absolute URL: {url}")

	def test_correlation_id_travels_to_the_gateway_and_back(self):
		"""The session's correlation id is what ties an event back to the attempt.

		Every gateway is handed it at initiation (as metadata, an order id, a session token …). It is
		the reason a webhook — or a payer returning on a link we minted — can be resolved to exactly
		one Payment Session Log.
		"""
		for key in GATEWAY_FIXTURES:
			with self.subTest(gateway=key):
				_controller, psl = self.initiate(key)
				self.assertTrue(psl.correlation_id)
				# Every gateway derives its idempotency key from the correlation id (Stripe namespaces
				# it per operation, e.g. "pi-create-<correlation>"), so the key always carries it.
				self.assertIn(psl.correlation_id, psl.idempotency_key)

	def test_gocardless_initiate_switches_to_the_mandated_charge_deadline(self):
		"""A direct debit settles over days, so it must not be escalated on the 72h checkout clock.

		`_should_have_mandate` puts the session on `Mandate Setup`, and `_initiate` then moves it to
		`Mandated Charge` — which is what buys it the 336h deadline in the reconciler.
		"""
		_controller, psl = self.initiate("GoCardless")
		self.assertEqual(psl.flow_type, FlowType.MANDATED_CHARGE.value)

	def test_a_second_attempt_supersedes_the_first(self):
		"""Picking another payment method abandons the attempt in flight.

		This is what makes Dokos' multi-method portal safe: one reference can be offered several
		gateways side by side, but only the latest attempt is ever live.
		"""
		payment_request = self.make_payment_request(
			GATEWAY_FIXTURES["Stripe"]["gateway"], self.mode_of_payment("Stripe")
		)
		_c1, first = self.initiate("Stripe", payment_request=payment_request)

		# The payer changes their mind and comes back through a different gateway.
		payment_request.db_set("payment_gateway", GATEWAY_FIXTURES["Stancer"]["gateway"])
		_c2, second = self.initiate("Stancer", payment_request=payment_request)

		first.reload()
		self.assertEqual(first.status, SessionStates.ABANDONED.value)
		self.assertTrue(first.terminal)
		self.assertEqual(second.status, SessionStates.INITIATED.value)
		self.assertNotEqual(first.name, second.name)

	def test_a_refused_lyra_order_fails_the_session(self):
		"""Lyra's outcome lives in the POST body, so this is the JSON_BODY dispatcher's only proof."""
		from payments.controllers import PaymentController

		_controller, psl = self.initiate("Lyra")
		PaymentController.get_payment_url(psl.name)
		psl.db_set("gateway_reference", GATEWAY_FIXTURES["Lyra"]["failed_ref"])
		psl.reload()

		controller = PaymentController.for_gateway(GATEWAY_FIXTURES["Lyra"]["gateway"])
		controller.psl = psl
		controller.reconcile(psl, source="redirect")

		psl.reload()
		self.assertEqual(psl.status, SessionStates.FAILED.value)
		self.assertEqual(self.payment_entry_count(psl), 0)

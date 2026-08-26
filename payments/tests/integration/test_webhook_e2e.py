# Copyright (c) 2026, Dokos SAS and Contributors
# License: GNU General Public License v3. See license.txt

"""The webhook ingress, end to end, for every v2 gateway.

Covers the three buckets `payments.webhooks.handle` sorts an event into — **signed**, **unverified**
and **rejected** — plus replay and the redirect/webhook race.

The centrepiece is the trust model (`TestWebhookTrustModel`). HelloAsso only issues webhook signing
keys to *partner* accounts, so an ordinary association account has nothing to verify a signature
against. The v1 code simply trusted the body; the v2 ingress refused it outright. Neither is
acceptable, so an event from a gateway that *cannot* sign is used **only to identify the session** —
the state is then re-fetched from the gateway's own API.

The whole security argument rests on that middle case never reading state out of an unverified body,
and it is precisely the claim a mock at the method boundary cannot settle: to prove a forged body
cannot move a payment, you need a real API that *contradicts* it. That is what Microcks is for here.
"""

import frappe

from payments.tests.integration import webhook_fixtures as fx
from payments.tests.integration.base import (
	GATEWAY_FIXTURES,
	GOCARDLESS_WEBHOOK_SECRET,
	HELLOASSO_KEYLESS_GATEWAY,
	HELLOASSO_KEYLESS_MOP,
	HELLOASSO_WEBHOOK_SECRET,
	LYRA_SHOP_PASSWORD,
	STANCER_WEBHOOK_SECRET,
	STRIPE_WEBHOOK_SECRET,
	MicrocksPaymentTestCase,
)
from payments.types import SessionStates


def _paid_event(key, psl):
	"""A correctly-shaped, gateway-native event saying "this payment succeeded", plus its signer.

	The event id is derived from the session's correlation id, as a real gateway's would be unique per
	delivery. Reusing a constant would make one test's event look like a replay of another's.
	"""
	event_id = f"evt_{psl.correlation_id}"
	if key == "Stripe":
		body = fx.stripe_event(
			"payment_intent.succeeded",
			session_id=psl.gateway_reference,
			correlation_id=psl.correlation_id,
			event_id=event_id,
		)
		return fx.stripe_signed(body, STRIPE_WEBHOOK_SECRET)
	if key == "Stancer":
		body = fx.stancer_event(
			"payment.succeeded",
			payment_id="pay_ok",
			correlation_id=psl.correlation_id,
			event_id=event_id,
		)
		return fx.stancer_signed(body, STANCER_WEBHOOK_SECRET)
	if key == "GoCardless":
		body = fx.gocardless_event("confirmed", payment_id=psl.gateway_reference, event_id=event_id)
		return fx.gocardless_signed(body, GOCARDLESS_WEBHOOK_SECRET)
	if key == "HelloAsso":
		body = fx.helloasso_notification(
			correlation_id=psl.correlation_id, payment_id=700001, state="Authorized"
		)
		return fx.helloasso_signed(body, HELLOASSO_WEBHOOK_SECRET)
	if key == "Lyra":
		body = fx.lyra_payment(correlation_id=psl.correlation_id)
		return fx.lyra_signed(body, LYRA_SHOP_PASSWORD)
	raise AssertionError(f"no paid-event fixture for {key}")


# PayPal is excluded from the signed rows: it verifies by *calling PayPal*, so there is no local HMAC
# to compute and the verdict comes from the mock, whose verify-webhook-signature operation only ever
# answers SUCCESS. Braintree has no webhooks at all.
SIGNED_GATEWAYS = ["Stripe", "Stancer", "GoCardless", "HelloAsso", "Lyra"]


class TestWebhookIngressE2E(MicrocksPaymentTestCase):
	def _started_session(self, key):
		"""A session that has been initiated and sent to the gateway, ready to receive an event."""
		from payments.controllers import PaymentController

		_controller, psl = self.initiate(key)
		PaymentController.get_payment_url(psl.name)
		psl.reload()
		if key == "GoCardless":
			# In the real flow the payment id only exists once the mandate is completed on return;
			# a payment webhook necessarily arrives after that. Stand the session where it would be.
			psl.db_set("gateway_reference", GATEWAY_FIXTURES[key]["ok_ref"])
			psl.reload()
		return psl

	def test_signed_webhook_settles_the_session(self):
		"""Row 4: a genuine event drives the machine to Paid and books exactly one Payment Entry."""
		for key in SIGNED_GATEWAYS:
			with self.subTest(gateway=key):
				psl = self._started_session(key)
				body, headers = _paid_event(key, psl)

				result, _calls = self.post_webhook(GATEWAY_FIXTURES[key]["gateway"], body, headers)
				self.assertEqual(result["status"], "queued")

				psl.reload()
				self.assertEqual(psl.status, SessionStates.PAID.value)
				self.assertTrue(psl.terminal)

				log = frappe.get_last_doc("Payment Webhook Log")
				self.assertEqual(log.status, "Processed")
				self.assertTrue(log.signature_valid)
				self.assertEqual(log.payment_session_log, psl.name)

				# The Payment Entry is the point of the whole exercise — and it must be linked back,
				# because that link is what a payout books its fees against.
				self.assertTrue(psl.payment_entry, f"{key}: no Payment Entry was linked to the session")
				self.assertEqual(frappe.db.get_value("Payment Entry", psl.payment_entry, "docstatus"), 1)

	def test_a_replayed_webhook_changes_nothing(self):
		"""Row 5: the same event twice is dropped as a duplicate — not re-processed."""
		for key in SIGNED_GATEWAYS:
			with self.subTest(gateway=key):
				psl = self._started_session(key)
				body, headers = _paid_event(key, psl)
				gateway = GATEWAY_FIXTURES[key]["gateway"]

				first, first_calls = self.post_webhook(gateway, body, headers)
				self.assertEqual(first["status"], "queued")
				self.assertEqual(len(first_calls), 1)

				second, second_calls = self.post_webhook(gateway, body, headers)
				self.assertEqual(second["status"], "duplicate")
				# The real assertion: no work was even scheduled the second time.
				self.assertEqual(second_calls, [])

				self.assertEqual(
					frappe.db.count("Payment Webhook Log", {"gateway": gateway, "status": "Duplicate"}), 1
				)
				psl.reload()
				self.assertEqual(psl.status, SessionStates.PAID.value)
				self.assertEqual(
					self.payment_entry_count(psl),
					1,
					f"{key}: a replayed webhook created a second Payment Entry",
				)

	def test_a_forged_signature_is_refused(self):
		"""Row 6: a body that does not match its signature is rejected, and moves nothing."""
		for key in SIGNED_GATEWAYS:
			with self.subTest(gateway=key):
				psl = self._started_session(key)
				body, headers = _paid_event(key, psl)
				# Keep the signature; change the body underneath it.
				forged, headers = fx.tampered(body, headers)

				with self.assertRaises(frappe.PermissionError):
					self.post_webhook(GATEWAY_FIXTURES[key]["gateway"], forged, headers)

				log = frappe.get_last_doc("Payment Webhook Log")
				self.assertEqual(log.status, "Rejected")
				self.assertFalse(log.signature_valid)

				psl.reload()
				self.assertEqual(psl.status, SessionStates.STARTED.value)
				self.assertFalse(psl.payment_entry)

	def test_braintree_refuses_every_webhook(self):
		"""Row 6, Braintree: it has no webhooks, so there is nothing an event could ever authenticate
		against. `_verify_webhook_signature` returns False unconditionally and `_accept_unsigned_webhook`
		defaults to False — so the ingress must refuse, not fall through to the unverified path."""
		psl = self._started_session("Braintree")
		body, headers = fx.stripe_signed({"id": "evt_x", "type": "payment_intent.succeeded"}, "nope")

		with self.assertRaises(frappe.PermissionError):
			self.post_webhook(GATEWAY_FIXTURES["Braintree"]["gateway"], body, headers)

		self.assertEqual(frappe.get_last_doc("Payment Webhook Log").status, "Rejected")
		psl.reload()
		self.assertEqual(psl.status, SessionStates.STARTED.value)

	def test_redirect_and_webhook_race_books_one_payment_entry(self):
		"""Row 7: the payer lands back on the site at the same moment the webhook arrives.

		This is the regression test for the duplicate Payment Entries that the
		`cancel_duplicate_payment_entries` patch had to clean up. Both legs settle the same session;
		exactly one Payment Entry may exist afterwards.
		"""
		from payments.controllers import PaymentController

		# Lyra earns its place here beyond the race itself: the redirect leg re-polls `Order/Get`, which
		# is the only test that drives the JSON_BODY dispatcher's *ok* case (the refused case is covered
		# in test_checkout_e2e). Without it a dispatcher with its cases mis-mapped would still go green.
		for key in ("Stripe", "Stancer", "Lyra"):
			with self.subTest(gateway=key):
				psl = self._started_session(key)
				body, headers = _paid_event(key, psl)

				# The redirect leg re-polls the gateway (it never trusts the redirect's own payload).
				controller = PaymentController.for_gateway(GATEWAY_FIXTURES[key]["gateway"])
				controller.psl = psl
				controller.reconcile(psl, source="redirect")

				# …and the webhook lands too.
				self.post_webhook(GATEWAY_FIXTURES[key]["gateway"], body, headers)

				psl.reload()
				self.assertEqual(psl.status, SessionStates.PAID.value)
				self.assertEqual(
					self.payment_entry_count(psl),
					1,
					f"{key}: the redirect and the webhook each booked a Payment Entry",
				)

	def test_lyra_settles_on_a_form_encoded_ipn(self):
		"""The legacy notification format, through the real ingress: _decode_webhook_body's whole point."""
		psl = self._started_session("Lyra")
		body, headers = fx.lyra_signed_form(
			fx.lyra_payment(correlation_id=psl.correlation_id), LYRA_SHOP_PASSWORD
		)
		result, _calls = self.post_webhook(GATEWAY_FIXTURES["Lyra"]["gateway"], body, headers)

		self.assertEqual(result["status"], "queued")
		psl.reload()
		self.assertEqual(psl.status, SessionStates.PAID.value)
		self.assertTrue(psl.payment_entry)


class TestWebhookTrustModel(MicrocksPaymentTestCase):
	"""Row 14 — a gateway that cannot sign, and the guarantee that buys us.

	Every test here uses the keyless HelloAsso gateway, whose events can never be verified. What must
	hold is that an unverified event is treated as a *hint about which session* and nothing more.
	"""

	def _keyless_session(self, gateway_reference: str):
		"""A started session on the keyless gateway, pointed at a chosen checkout intent."""
		from payments.controllers import PaymentController

		_controller, psl = self.initiate_gateway(HELLOASSO_KEYLESS_GATEWAY, HELLOASSO_KEYLESS_MOP)
		PaymentController.get_payment_url(psl.name)
		# The mock answers for this intent id; it is what the re-fetch will read the truth from.
		psl.db_set("gateway_reference", gateway_reference)
		psl.reload()
		return psl

	def test_a_forged_body_cannot_move_a_payment(self):
		"""The invariant the whole trust model rests on.

		An attacker posts an unsigned notification claiming the payment succeeded. They can do this:
		the gateway has no key, so nothing can be verified. But the session's *state* is not read from
		their body — it is re-fetched from HelloAsso, which says the payment was **Refused**.

		So the session must end Failed, and no money may be booked. The worst an attacker can achieve
		is to make us re-poll a session we already own, which is idempotent.
		"""
		psl = self._keyless_session("ci_failed")

		body, headers = fx.helloasso_unsigned(
			fx.helloasso_notification(
				correlation_id=psl.correlation_id, payment_id=700002, state="Authorized"
			)
		)
		result, _calls = self.post_webhook(HELLOASSO_KEYLESS_GATEWAY, body, headers)

		self.assertEqual(result["status"], "queued-unverified")

		psl.reload()
		self.assertEqual(
			psl.status,
			SessionStates.FAILED.value,
			"a forged body claiming success moved the session — the API said Refused",
		)
		self.assertFalse(psl.payment_entry, "a forged webhook booked a Payment Entry")
		self.assertEqual(self.payment_entry_count(psl), 0)

		log = frappe.get_last_doc("Payment Webhook Log")
		self.assertEqual(log.status, "Processed")
		self.assertFalse(log.signature_valid)

	def test_an_unverified_body_still_identifies_the_session(self):
		"""The body is not worthless — it is the only thing that says *which* session this is about.

		Reading the correlation id out of it is safe: naming a session you do not own gets you nothing,
		because the state still comes from the gateway. Here the API says Authorized, and the session
		is settled — driven by an event that was never verified.
		"""
		psl = self._keyless_session("ci_ok")

		body, headers = fx.helloasso_unsigned(
			fx.helloasso_notification(
				correlation_id=psl.correlation_id, payment_id=700001, state="Authorized"
			)
		)
		self.post_webhook(HELLOASSO_KEYLESS_GATEWAY, body, headers)

		psl.reload()
		self.assertEqual(psl.status, SessionStates.PAID.value)
		self.assertEqual(frappe.get_last_doc("Payment Webhook Log").payment_session_log, psl.name)

	def test_an_unverified_body_from_the_wrong_source_is_refused(self):
		"""Keyless is not open house: HelloAsso's own egress IPs are the only thing left to check.

		`_accept_unsigned_webhook` is what decides whether an unverifiable event may be used as a hint
		at all, and its answer is "only if it came from HelloAsso".
		"""
		psl = self._keyless_session("ci_ok")

		body, headers = fx.helloasso_unsigned(
			fx.helloasso_notification(
				correlation_id=psl.correlation_id, payment_id=700001, state="Authorized"
			),
			from_helloasso=False,
		)

		with self.assertRaises(frappe.PermissionError):
			self.post_webhook(HELLOASSO_KEYLESS_GATEWAY, body, headers)

		self.assertEqual(frappe.get_last_doc("Payment Webhook Log").status, "Rejected")
		psl.reload()
		self.assertEqual(psl.status, SessionStates.STARTED.value)

	def test_a_bad_signature_is_never_downgraded_to_unverified(self):
		"""When a key *is* configured, a bad signature is an attack, not a keyless account.

		This is the line between the two buckets, and the one that would quietly undo the whole model
		if it moved: a gateway that can sign must never be allowed to fall back to "unverified".
		"""
		from payments.controllers import PaymentController

		_controller, psl = self.initiate("HelloAsso")
		PaymentController.get_payment_url(psl.name)
		psl.db_set("gateway_reference", "ci_ok")

		body, headers = fx.helloasso_signed(
			fx.helloasso_notification(
				correlation_id=psl.correlation_id, payment_id=700001, state="Authorized"
			),
			"the-wrong-key",
		)

		with self.assertRaises(frappe.PermissionError):
			self.post_webhook(GATEWAY_FIXTURES["HelloAsso"]["gateway"], body, headers)

		log = frappe.get_last_doc("Payment Webhook Log")
		self.assertEqual(log.status, "Rejected")
		self.assertFalse(log.signature_valid)
		psl.reload()
		self.assertEqual(psl.status, SessionStates.STARTED.value)

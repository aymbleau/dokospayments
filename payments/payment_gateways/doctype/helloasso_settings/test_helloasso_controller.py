# Copyright (c) 2026, Dokos SAS and contributors
# For license information, please see license.txt

import hmac
from hashlib import sha256
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from payments.payment_gateways.doctype.helloasso_settings.helloasso_controller import (
	HelloAssoController,
)
from payments.types import SessionStates, TxData

GATEWAY = "_Test HelloAsso V2"
SLUG = "mon-asso"


def _settings(**overrides):
	settings = MagicMock()
	defaults = {
		"organization_slug": SLUG,
		"contains_donation": 0,
		"enable_sepa": 0,
		"installments": 1,
		"installment_interval_days": 30,
	}
	defaults.update(overrides)
	settings.get.side_effect = defaults.get
	return settings


class TestHelloAssoController(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not frappe.db.exists("Payment Gateway", GATEWAY):
			frappe.get_doc(
				{
					"doctype": "Payment Gateway",
					"gateway": GATEWAY,
					"gateway_settings": "HelloAsso Settings",
				}
			).insert(ignore_permissions=True)

	def setUp(self):
		# Settling a session commits (see PaymentController._settle), so the previous run's rows
		# outlive its rollback and have to be cleared rather than assumed gone.
		frappe.db.delete("Payment Reconciliation Issue")
		frappe.db.delete("Payment Session Log Line")
		frappe.db.delete("Payment Session Log")

	def _psl(self, **kwargs):
		psl = frappe.new_doc("Payment Session Log")
		psl.payment_gateway = GATEWAY
		for key, value in kwargs.items():
			setattr(psl, key, value)
		psl.insert(ignore_permissions=True)
		return psl

	def _controller(self, **overrides):
		return HelloAssoController(GATEWAY, settings=_settings(**overrides))

	# ---- registration ----------------------------------------------------
	def test_is_v2_gateway(self):
		from payments.utils import is_v2_gateway

		self.assertTrue(is_v2_gateway(GATEWAY))

	# ---- initiate --------------------------------------------------------
	def test_initiate_creates_checkout_intent(self):
		controller = self._controller()
		controller._api = MagicMock()
		controller._api.create_checkout_intent.return_value = {
			"id": 4242,
			"redirectUrl": "https://helloasso.test/checkout/4242",
		}

		psl = self._psl()
		tx = TxData(amount=100.0, currency="EUR", reference_doctype="User", reference_docname="Administrator")
		with patch(
			"payments.payment_gateways.doctype.helloasso_settings.helloasso_controller.get_url",
			side_effect=lambda u: "https://site.test" + u,
		):
			payload = controller._initiate(psl, tx)

		self.assertEqual(payload.gateway_reference, 4242)
		self.assertEqual(payload.redirect_url, "https://helloasso.test/checkout/4242")

		slug, body = controller._api.create_checkout_intent.call_args.args
		self.assertEqual(slug, SLUG)
		# Amounts are sent in cents, and the whole total is taken up front when there is one instalment.
		self.assertEqual(body["totalAmount"], 10000)
		self.assertEqual(body["initialAmount"], 10000)
		self.assertEqual(body["terms"], [])
		# The correlation id is what maps every later notification back to this session.
		self.assertEqual(body["metadata"]["psl"], psl.correlation_id)
		self.assertEqual(body["returnUrl"], f"https://site.test/payment-return?psl={psl.correlation_id}")

	def test_initiate_passes_donation_and_sepa_flags(self):
		controller = self._controller(contains_donation=1, enable_sepa=1)
		controller._api = MagicMock()
		controller._api.create_checkout_intent.return_value = {"id": 1, "redirectUrl": "x"}

		with patch(
			"payments.payment_gateways.doctype.helloasso_settings.helloasso_controller.get_url",
			side_effect=lambda u: u,
		):
			controller._initiate(
				self._psl(),
				TxData(
					amount=10.0, currency="EUR", reference_doctype="User", reference_docname="Administrator"
				),
			)

		_slug, body = controller._api.create_checkout_intent.call_args.args
		self.assertTrue(body["containsDonation"])
		self.assertTrue(body["paymentOptions"]["enableSepa"])

	def test_start_goes_through_the_disclaimer_page(self):
		psl = self._psl()
		controller = self._controller()
		with patch(
			"payments.payment_gateways.doctype.helloasso_settings.helloasso_controller.get_url",
			side_effect=lambda u: "https://site.test" + u,
		):
			self.assertEqual(
				controller._start(psl), f"https://site.test/helloasso_checkout?psl={psl.correlation_id}"
			)

	# ---- instalments -----------------------------------------------------
	def test_build_terms_single_instalment(self):
		self.assertEqual(self._controller()._build_terms(10000), [])

	def test_build_terms_splits_and_sums_exactly(self):
		controller = self._controller(installments=3, installment_interval_days=30)
		terms = controller._build_terms(10000)

		# Two *scheduled* terms; the first instalment is the immediate initialAmount.
		self.assertEqual(len(terms), 2)
		self.assertEqual([t["amount"] for t in terms], [3333, 3333])

		# HelloAsso's invariant: initialAmount + terms == totalAmount, to the cent.
		initial = 10000 - sum(t["amount"] for t in terms)
		self.assertEqual(initial, 3334)
		self.assertEqual(initial + sum(t["amount"] for t in terms), 10000)

	def test_initiate_with_instalments_keeps_the_remainder_up_front(self):
		controller = self._controller(installments=3)
		controller._api = MagicMock()
		controller._api.create_checkout_intent.return_value = {"id": 1, "redirectUrl": "x"}

		with patch(
			"payments.payment_gateways.doctype.helloasso_settings.helloasso_controller.get_url",
			side_effect=lambda u: u,
		):
			controller._initiate(
				self._psl(),
				TxData(
					amount=100.0, currency="EUR", reference_doctype="User", reference_docname="Administrator"
				),
			)

		_slug, body = controller._api.create_checkout_intent.call_args.args
		self.assertEqual(body["initialAmount"] + sum(t["amount"] for t in body["terms"]), body["totalAmount"])

	# ---- webhook authenticity --------------------------------------------
	def test_verify_webhook_signature(self):
		secret = "s3cr3t-signing-key"
		raw = b'{"eventType":"Payment","data":{"id":1,"state":"Authorized"}}'
		signature = hmac.new(secret.encode(), raw, sha256).hexdigest()

		settings = _settings()
		settings.get_password.return_value = secret
		controller = HelloAssoController(GATEWAY, settings=settings)

		request = MagicMock()
		request.headers = {"X-HA-Signature": signature}
		request.get_data.return_value = raw
		self.assertTrue(controller._verify_webhook_signature(request))

		request.get_data.return_value = raw + b" "  # tampered body
		self.assertFalse(controller._verify_webhook_signature(request))

	def test_verify_webhook_signature_without_a_key(self):
		settings = _settings()
		settings.get_password.return_value = None
		controller = HelloAssoController(GATEWAY, settings=settings)

		request = MagicMock()
		request.headers = {}
		request.get_data.return_value = b"{}"
		self.assertFalse(controller._verify_webhook_signature(request))

	def test_unsigned_webhook_accepted_only_from_helloasso_and_only_without_a_key(self):
		keyless = _settings()
		keyless.get_password.return_value = None
		controller = HelloAssoController(GATEWAY, settings=keyless)

		from_helloasso = MagicMock()
		from_helloasso.headers = {}
		from_helloasso.remote_addr = "51.138.206.200"
		self.assertTrue(controller._accept_unsigned_webhook(from_helloasso))

		from_anywhere_else = MagicMock()
		from_anywhere_else.headers = {}
		from_anywhere_else.remote_addr = "203.0.113.9"
		self.assertFalse(controller._accept_unsigned_webhook(from_anywhere_else))

		# A partner account HAS a key, so an unsigned event is an attack, not a keyless account.
		with_key = _settings()
		with_key.get_password.return_value = "a-key"
		self.assertFalse(
			HelloAssoController(GATEWAY, settings=with_key)._accept_unsigned_webhook(from_helloasso)
		)

	# ---- event parsing ---------------------------------------------------
	def test_parse_webhook_event_synthesises_a_stable_event_id(self):
		controller = self._controller()

		def request_for(body):
			request = MagicMock()
			request.get_data.return_value = frappe.as_json(body)
			return request

		authorized = {"eventType": "Payment", "data": {"id": 77, "state": "Authorized"}}

		first, ref, _decoded = controller._parse_webhook_event(request_for(authorized))
		retry, _ref, _decoded = controller._parse_webhook_event(request_for(authorized))
		# A HelloAsso retry of the same delivery must collide, so the ingress drops it as a duplicate.
		self.assertEqual(first, retry)
		self.assertEqual(ref, 77)

		# ...but a genuinely different event for the same payment must not.
		refunded = {"eventType": "Payment", "data": {"id": 77, "state": "Refunded"}}
		later, _ref, _decoded = controller._parse_webhook_event(request_for(refunded))
		self.assertNotEqual(first, later)

	def test_find_session_log_by_metadata(self):
		psl = self._psl()
		controller = self._controller()

		self.assertEqual(
			controller.find_session_log({"metadata": {"psl": psl.correlation_id}}),
			psl.name,
		)
		# An Order notification nests the metadata one level down.
		self.assertEqual(
			controller.find_session_log({"data": {"metadata": {"psl": psl.correlation_id}}}),
			psl.name,
		)

	# ---- state mapping ---------------------------------------------------
	def test_map_remote_state(self):
		controller = self._controller()
		cases = {
			"Authorized": SessionStates.PAID,
			"Refused": SessionStates.FAILED,
			"Refunded": SessionStates.REFUNDED,
			"Pending": SessionStates.PROCESSING,
			"WaitingBankValidation": SessionStates.PROCESSING,
		}
		for state, expected in cases.items():
			with self.subTest(state=state):
				self.assertEqual(
					controller._map_remote_state({"eventType": "Payment", "data": {"state": state}}),
					expected,
				)

	def test_contested_holds_the_state_and_opens_an_issue(self):
		psl = self._psl(amount=50, currency="EUR", gateway_reference="1")
		psl.transition(SessionStates.PAID, source="webhook")

		controller = self._controller()
		controller.psl = psl

		state = controller._map_remote_state({"eventType": "Payment", "data": {"state": "Contested"}})

		# A chargeback must not quietly rewrite the payment's state...
		self.assertEqual(state, SessionStates.PAID)
		# ...it has to surface to a human.
		self.assertTrue(
			frappe.db.exists(
				"Payment Reconciliation Issue", {"payment_session_log": psl.name, "status": "Open"}
			)
		)

	# ---- reconciler poll -------------------------------------------------
	def test_fetch_remote_state_reads_the_order(self):
		psl = self._psl(gateway_reference=4242)
		controller = self._controller()
		controller._api = MagicMock()
		controller._api.get_checkout_intent.return_value = {
			"order": {"payments": [{"id": 9, "state": "Authorized"}]}
		}

		state, payload = controller._fetch_remote_state(psl)
		self.assertEqual(state, SessionStates.PAID)
		self.assertTrue(payload["_polled"])

	def test_fetch_remote_state_abandons_a_checkout_with_no_order(self):
		psl = self._psl(gateway_reference=4242)
		controller = self._controller()
		controller._api = MagicMock()
		controller._api.get_checkout_intent.return_value = {}

		# Fresh: the payer may still be on HelloAsso.
		state, _payload = controller._fetch_remote_state(psl)
		self.assertEqual(state, SessionStates.PROCESSING)

		# Past HelloAsso's 45-minute abandonment window: it is not going to happen.
		psl.db_set("creation", "2020-01-01 00:00:00")
		psl.reload()
		state, _payload = controller._fetch_remote_state(psl)
		self.assertEqual(state, SessionStates.ABANDONED)

	# ---- end to end through the state machine ----------------------------
	def test_process_response_drives_the_session_to_paid(self):
		psl = self._psl(gateway_reference=4242)
		controller = self._controller()
		event = {
			"eventType": "Payment",
			"data": {"id": 9, "state": "Authorized"},
			"metadata": {"psl": psl.correlation_id},
		}

		with patch.object(controller, "_reference_document", return_value=None):
			controller.process_response(psl, event, "webhook")

		psl.reload()
		self.assertEqual(psl.status, SessionStates.PAID.value)
		self.assertTrue(psl.terminal)
		# The payment id — not the checkout intent id — is what a refund needs.
		self.assertEqual(psl.gateway_charge_id, "9")

	def test_refund_requires_a_payment_id(self):
		psl = self._psl(gateway_reference=4242, amount=50)
		controller = self._controller()
		controller._api = MagicMock()

		self.assertRaises(frappe.ValidationError, controller._refund, psl)

		psl.db_set("gateway_charge_id", "9")
		psl.reload()
		controller._refund(psl)
		self.assertEqual(controller._api.refund_payment.call_args.args[0], "9")

# Copyright (c) 2026, Dokos SAS and contributors
# For license information, please see license.txt

import hmac
import io
import json
import unittest
from contextlib import contextmanager
from hashlib import sha256
from unittest.mock import MagicMock, patch
from urllib.parse import quote, urlencode

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_to_date, now_datetime

from payments.payment_gateways.doctype.lyra_settings.api import LyraAPIError, LyraOrdersAPI
from payments.payment_gateways.doctype.lyra_settings.lyra_controller import (
	_REDIRECT_TIMEOUT_SECONDS,
	LyraController,
	_payment_request_party,
	ingest_jrfi,
)
from payments.payment_gateways.doctype.lyra_settings.lyra_settings import (
	_PLAIN_FILE_DAYS,
	parse_ipn_body,
	verify_kr_hash,
)
from payments.payouts import _gateway_company
from payments.tests.utils import settlement_in_transaction
from payments.types import FlowType, RemoteServerInitiationPayload, SessionStates, TxData

GATEWAY = "_Test Lyra V2"
# A second gateway, deliberately left without a Mode of Payment Account: the sweep's precondition is
# what it is here to exercise.
_UNFUNDED_GATEWAY = "_Test Lyra V2 Unfunded"
PASSWORD = "testpassword_DEMOPRIVATEKEY"
_MODULE = "payments.payment_gateways.doctype.lyra_settings.lyra_controller"
_API_BASE = "payments.payment_gateways.doctype.lyra_settings.api.base"
_PARSER = "payments.payment_gateways.doctype.lyra_settings.jrfi_parser"
# CI installs only payments + erpnext, so the DDH sweep tests skip there instead of erroring.
_COMPANY = frappe.db.get_value("Company", {}, "name")
_SETTLEMENT_MODE = "_Test Lyra Settlement"
_CAN_SWEEP = bool(frappe.db.exists("DocType", "DDH Inbound File")) and bool(_COMPANY)
_SWEEP_REQUIREMENTS = "needs dokos_data_hub installed and a Company"
_RAW_JRFI = b"raw-jrfi-bytes"
# A dangling link on purpose: the sweep only ever asks whether a Journal Entry name is there.
_STAND_IN_JE = "ACC-JV-TEST-00001"


def _ddh_inbound_file_class():
	from dokos_data_hub.dokos_data_hub.doctype.ddh_inbound_file.ddh_inbound_file import DDHInboundFile

	return DDHInboundFile


def _ddh_connection_class():
	from dokos_data_hub.dokos_data_hub.doctype.ddh_connection.ddh_connection import DDHConnection

	return DDHConnection


@contextmanager
def _sweep_kept_in_the_test_transaction():
	"""Keep the sweep's commit and full rollback from escaping the test transaction.

	Savepoint rollbacks stay real — the failure tests rely on them to undo a half-booked payout.
	"""
	real_rollback = frappe.db.rollback

	def rollback_savepoints_only(*args, save_point=None, **kwargs):
		if save_point:
			real_rollback(save_point=save_point)

	with (
		patch.object(frappe.db, "commit"),
		patch.object(frappe.db, "rollback", rollback_savepoints_only),
	):
		yield


def _patch_file_stream(content: bytes = _RAW_JRFI, error: Exception | None = None):
	"""Stub DDH's transport boundary only; the query, status writes and issue linkage stay real."""

	@contextmanager
	def stream(self):
		if error:
			raise error
		yield io.BytesIO(content)

	return patch.object(_ddh_inbound_file_class(), "get_file_stream", stream)


def _payment_answer(order_id, transactions, order_status="PAID"):
	"""A V4/Payment-shaped kr-answer. The escaped ``\\/`` in _type exercises the hash unescape."""
	return {
		"shopId": "12345678",
		"orderStatus": order_status,
		"orderCycle": "CLOSED",
		"orderDetails": {"orderId": order_id, "_type": "V4\\/OrderDetails"},
		"transactions": transactions,
		"_type": "V4\\/Payment",
	}


def _debit(**overrides) -> dict:
	"""A settled DEBIT transaction, the shape every paid Lyra answer carries."""
	return {
		"uuid": "txn-uuid",
		"operationType": "DEBIT",
		"status": "PAID",
		"detailedStatus": "AUTHORISED",
		"amount": 5000,
	} | overrides


def _test_customer() -> str:
	"""A customer to hang a stored card on, with no gateway reference of its own yet."""
	name = "_Test Lyra Card Customer"
	if not frappe.db.exists("Customer", name):
		frappe.get_doc({"doctype": "Customer", "customer_name": name}).insert(ignore_permissions=True)
	frappe.db.delete("Payment Gateways References", {"parenttype": "Customer", "parent": name})
	frappe.clear_document_cache("Customer", name)
	return name


def _signed_ipn(answer: dict, password: str, fmt: str = "json") -> str:
	"""Build a signed IPN body (JSON or form-encoded), hashing the kr-answer exactly as Lyra does."""
	kr_answer = json.dumps(answer, separators=(",", ":"))
	kr_hash = hmac.new(password.encode(), kr_answer.replace("\\/", "/").encode(), sha256).hexdigest()
	fields = {"kr-answer": kr_answer, "kr-hash": kr_hash, "kr-hash-key": "password"}
	return json.dumps(fields) if fmt == "json" else urlencode(fields)


class TestLyraController(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		for gateway in (GATEWAY, _UNFUNDED_GATEWAY):
			if not frappe.db.exists("Payment Gateway", gateway):
				frappe.get_doc(
					{"doctype": "Payment Gateway", "gateway": gateway, "gateway_settings": "Lyra Settings"}
				).insert(ignore_permissions=True)

	def _seed_settlement_accounts(self):
		"""Give GATEWAY the Mode of Payment Account the sweep's precondition looks for.

		Scoped to the company the precondition itself resolves for the gateway, so the fixture answers
		the same lookup the sweep makes rather than merely the first company on the site. Any real
		account of the right root type does: no Journal Entry is ever posted here (``ingest_jrfi`` is
		patched out), only the sweep's precondition is being satisfied.
		"""
		company = _gateway_company(GATEWAY)
		if frappe.db.exists("Mode of Payment Account", {"payment_gateway": GATEWAY, "company": company}):
			return

		asset = frappe.db.get_value(
			"Account", {"company": company, "root_type": "Asset", "is_group": 0}, "name"
		)
		expense = frappe.db.get_value(
			"Account", {"company": company, "root_type": "Expense", "is_group": 0}, "name"
		)
		if not asset or not expense:
			# Fail here rather than insert a half-built row: the sweep tests would otherwise all fail
			# as "Captured != Completed" and point at the sweep instead of at the fixture.
			raise AssertionError(
				f"Company {company} has no leaf Asset and Expense account to build the settlement fixture"
			)

		# Reuse the mode if a previous run committed one: the sweep commits per file, so this fixture
		# outlives the test transaction and only its row for *this* company may be missing.
		mode = (
			frappe.get_doc("Mode of Payment", _SETTLEMENT_MODE)
			if frappe.db.exists("Mode of Payment", _SETTLEMENT_MODE)
			else frappe.get_doc(
				{"doctype": "Mode of Payment", "mode_of_payment": _SETTLEMENT_MODE, "type": "Bank"}
			)
		)
		mode.append(
			"accounts",
			{
				"company": company,
				"payment_gateway": GATEWAY,
				"default_account": asset,
				"clearing_account": asset,
				"fee_account": expense,
				"tax_account": expense,
			},
		)
		mode.save(ignore_permissions=True)

	def setUp(self):
		# Settling a session commits (see PaymentController._settle), so the previous run's rows
		# outlive its rollback and have to be cleared rather than assumed gone.
		frappe.db.delete("Payment Reconciliation Issue")
		frappe.db.delete("Payment Session Log Line")
		frappe.db.delete("Payment Session Log")
		if _CAN_SWEEP:
			self._seed_settlement_accounts()

	def _psl(self, **kwargs):
		psl = frappe.new_doc("Payment Session Log")
		psl.payment_gateway = GATEWAY
		for key, value in kwargs.items():
			setattr(psl, key, value)
		psl.insert(ignore_permissions=True)
		return psl

	def _controller(self, gateway: str = GATEWAY, **settings_attrs):
		settings = MagicMock()
		settings.get_api_password.return_value = PASSWORD
		# Key-aware so a fieldname typo in the controller reads as unset rather than as a MagicMock.
		settings.get.side_effect = lambda key, default=None: settings_attrs.get(key, default)
		for key, value in settings_attrs.items():
			setattr(settings, key, value)
		return LyraController(gateway, settings=settings)

	# ---- registration ----------------------------------------------------
	def test_is_v2_gateway(self):
		from payments.utils import is_v2_gateway

		self.assertTrue(is_v2_gateway(GATEWAY))

	# ---- pure helpers ----------------------------------------------------
	def test_verify_kr_hash_unescapes_before_hashing(self):
		answer = _payment_answer("ord1", [{"uuid": "u1", "status": "PAID", "detailedStatus": "AUTHORISED"}])
		kr_answer = json.dumps(answer, separators=(",", ":"))
		self.assertIn("\\/", kr_answer)  # the body really does contain escaped slashes

		good = hmac.new(PASSWORD.encode(), kr_answer.replace("\\/", "/").encode(), sha256).hexdigest()
		self.assertTrue(verify_kr_hash(kr_answer, good, PASSWORD))

		# A hash computed over the still-escaped string (i.e. forgetting to unescape) must be rejected.
		wrong = hmac.new(PASSWORD.encode(), kr_answer.encode(), sha256).hexdigest()
		self.assertFalse(verify_kr_hash(kr_answer, wrong, PASSWORD))

		# Tampering with the body invalidates the signature.
		self.assertFalse(verify_kr_hash(kr_answer + " ", good, PASSWORD))
		# Missing inputs never verify.
		self.assertFalse(verify_kr_hash(kr_answer, "", PASSWORD))

	def test_parse_ipn_body_handles_both_envelopes(self):
		answer = _payment_answer("ord1", [{"uuid": "u1", "status": "PAID", "detailedStatus": "AUTHORISED"}])
		for fmt in ("json", "form"):
			with self.subTest(fmt=fmt):
				decoded = parse_ipn_body(_signed_ipn(answer, PASSWORD, fmt=fmt))
				self.assertEqual(decoded["kr-answer"]["orderStatus"], "PAID")
				self.assertEqual(decoded["kr-answer"]["orderDetails"]["orderId"], "ord1")
				self.assertTrue(decoded["kr-answer-raw"])
				self.assertTrue(decoded["kr-hash"])

	# ---- initiate / start ------------------------------------------------
	def test_initiate_creates_a_payment_order(self):
		controller = self._controller()
		controller.settings.get_charges_api.return_value.create_payment_order.return_value = {
			"orderId": None,  # Lyra echoes orderId; falls back to correlation_id when absent
			"paymentURL": "https://lyra.test/pay/xyz",
			"paymentOrderId": "po_1",
		}
		psl = self._psl()
		tx = TxData(amount=50.00, currency="EUR", reference_doctype="User", reference_docname="Administrator")

		with patch(
			"payments.payment_gateways.doctype.lyra_settings.lyra_controller.get_url",
			side_effect=lambda u: "https://site.test" + u,
		):
			payload = controller._initiate(psl, tx)

		self.assertIsInstance(payload, RemoteServerInitiationPayload)
		self.assertEqual(payload.redirect_url, "https://lyra.test/pay/xyz")
		self.assertEqual(payload.gateway_reference, psl.correlation_id)

		body = controller.settings.get_charges_api.return_value.create_payment_order.call_args.args[0]
		self.assertEqual(body["amount"], 5000)
		self.assertEqual(body["currency"], "EUR")
		self.assertEqual(body["orderId"], psl.correlation_id)
		self.assertEqual(body["channelOptions"], {"channelType": "URL"})
		self.assertEqual(body["returnUrl"], f"https://site.test/payment-return?psl={psl.correlation_id}")
		# Lyra auto-redirects the buyer back to returnUrl instead of leaving them on its confirmation page.
		self.assertEqual(body["redirectSuccessTimeout"], _REDIRECT_TIMEOUT_SECONDS)
		self.assertEqual(body["redirectErrorTimeout"], _REDIRECT_TIMEOUT_SECONDS)
		self.assertEqual(body["metadata"]["psl"], psl.correlation_id)

	def test_start_returns_the_hosted_url(self):
		psl = self._psl()
		psl.db_set("initiation_payload", frappe.as_json({"paymentURL": "https://lyra.test/pay/xyz"}))
		psl.reload()
		self.assertEqual(self._controller()._start(psl), "https://lyra.test/pay/xyz")

	# ---- webhook authenticity --------------------------------------------
	def test_verify_webhook_signature(self):
		controller = self._controller()
		answer = _payment_answer("ord1", [{"uuid": "u1", "status": "PAID", "detailedStatus": "AUTHORISED"}])

		request = MagicMock()
		request.get_data.return_value = _signed_ipn(answer, PASSWORD, fmt="form")
		self.assertTrue(controller._verify_webhook_signature(request))

		# Wrong password → rejected.
		controller.settings.get_api_password.return_value = "the-wrong-password"
		self.assertFalse(controller._verify_webhook_signature(request))

	# ---- event parsing ---------------------------------------------------
	def test_parse_webhook_event_synthesises_a_stable_event_id(self):
		controller = self._controller()
		authorized = {
			"kr-answer": _payment_answer(
				"ord1", [{"uuid": "u1", "status": "PAID", "detailedStatus": "AUTHORISED"}]
			)
		}

		first, ref, _decoded = controller._parse_webhook_event(authorized)
		retry, _ref, _decoded = controller._parse_webhook_event(authorized)
		self.assertEqual(first, retry)  # a Lyra retry collides → dropped as duplicate
		self.assertEqual(ref, "ord1")

		# A genuinely later state for the same transaction must not collide.
		captured = {
			"kr-answer": _payment_answer(
				"ord1", [{"uuid": "u1", "status": "PAID", "detailedStatus": "CAPTURED"}]
			)
		}
		later, _ref, _decoded = controller._parse_webhook_event(captured)
		self.assertNotEqual(first, later)

	def test_find_session_log_by_order_id_and_metadata(self):
		psl = self._psl()
		controller = self._controller()

		by_order = {"kr-answer": {"orderDetails": {"orderId": psl.correlation_id}}}
		self.assertEqual(controller.find_session_log(by_order), psl.name)

		by_metadata = {"kr-answer": {"metadata": {"psl": psl.correlation_id}}}
		self.assertEqual(controller.find_session_log(by_metadata), psl.name)

	# ---- state mapping ---------------------------------------------------
	def test_map_remote_state(self):
		controller = self._controller()
		cases = {
			"AUTHORISED": SessionStates.PAID,
			"CAPTURED": SessionStates.PAID,
			"ACCEPTED": SessionStates.PAID,
			"PRE_AUTHORISED": SessionStates.PAID,
			"AUTHORISED_TO_VALIDATE": SessionStates.PROCESSING,  # manual validation is NOT paid
			"WAITING_AUTHORISATION": SessionStates.PROCESSING,
			"UNDER_VERIFICATION": SessionStates.PROCESSING,
			"REFUSED": SessionStates.FAILED,
			"CANCELLED": SessionStates.FAILED,
			"EXPIRED": SessionStates.FAILED,
		}
		for detailed, expected in cases.items():
			with self.subTest(detailed=detailed):
				status = (
					"PAID"
					if expected == SessionStates.PAID
					else ("UNPAID" if expected == SessionStates.FAILED else "RUNNING")
				)
				decoded = {
					"kr-answer": _payment_answer(
						"ord1",
						[
							{
								"uuid": "u1",
								"operationType": "DEBIT",
								"status": status,
								"detailedStatus": detailed,
							}
						],
					)
				}
				self.assertEqual(controller._map_remote_state(decoded), expected)

	def test_map_remote_state_abandoned(self):
		decoded = {"kr-answer": _payment_answer("ord1", [], order_status="ABANDONED")}
		self.assertEqual(self._controller()._map_remote_state(decoded), SessionStates.ABANDONED)

	def test_map_remote_state_refunds(self):
		controller = self._controller()
		controller.psl = self._psl(amount=50, currency="EUR")

		debit = {
			"uuid": "u1",
			"operationType": "DEBIT",
			"status": "PAID",
			"detailedStatus": "CAPTURED",
			"amount": 5000,
		}
		full_credit = {
			"uuid": "c1",
			"operationType": "CREDIT",
			"status": "PAID",
			"detailedStatus": "CAPTURED",
			"amount": 5000,
		}
		partial_credit = {
			"uuid": "c2",
			"operationType": "CREDIT",
			"status": "PAID",
			"detailedStatus": "CAPTURED",
			"amount": 2000,
		}

		self.assertEqual(
			controller._map_remote_state({"kr-answer": _payment_answer("ord1", [debit, full_credit])}),
			SessionStates.REFUNDED,
		)
		self.assertEqual(
			controller._map_remote_state({"kr-answer": _payment_answer("ord1", [debit, partial_credit])}),
			SessionStates.PARTIALLY_REFUNDED,
		)

	def test_map_remote_state_void_after_paid_is_a_refund(self):
		"""Refunding a not-yet-captured payment cancels its DEBIT (no CREDIT is issued). On an
		already-Paid session that is a full reversal → Refunded, not a chargeback."""
		controller = self._controller()
		controller.psl = self._psl(amount=50, currency="EUR")
		controller.psl.transition(SessionStates.PAID, source="webhook")

		decoded = {
			"kr-answer": _payment_answer(
				"ord1",
				[
					{
						"uuid": "u1",
						"operationType": "DEBIT",
						"status": "UNPAID",
						"detailedStatus": "CANCELLED",
					}
				],
			)
		}
		self.assertEqual(controller._map_remote_state(decoded), SessionStates.REFUNDED)
		# No spurious "chargeback" issue is opened for a legitimate void.
		self.assertFalse(
			frappe.db.exists(
				"Payment Reconciliation Issue",
				{"payment_session_log": controller.psl.name, "status": "Open"},
			)
		)

	def test_post_paid_failure_holds_state_and_opens_an_issue(self):
		psl = self._psl(amount=50, currency="EUR", gateway_reference="ord1")
		psl.transition(SessionStates.PAID, source="webhook")
		controller = self._controller()
		controller.psl = psl

		decoded = {
			"kr-answer": _payment_answer(
				"ord1",
				[
					{
						"uuid": "u1",
						"operationType": "DEBIT",
						"status": "UNPAID",
						"detailedStatus": "CAPTURE_FAILED",
					}
				],
			)
		}
		self.assertEqual(controller._map_remote_state(decoded), SessionStates.PAID)
		self.assertTrue(
			frappe.db.exists(
				"Payment Reconciliation Issue", {"payment_session_log": psl.name, "status": "Open"}
			)
		)

	# ---- reconciler poll -------------------------------------------------
	def test_fetch_remote_state_reads_the_order(self):
		psl = self._psl(gateway_reference="ord1")
		controller = self._controller()
		controller.settings.get_orders_api.return_value.get.return_value = _payment_answer(
			"ord1",
			[{"uuid": "u1", "operationType": "DEBIT", "status": "PAID", "detailedStatus": "AUTHORISED"}],
		)
		state, payload = controller._fetch_remote_state(psl)
		self.assertEqual(state, SessionStates.PAID)
		self.assertTrue(payload["_polled"])

	def test_fetch_remote_state_abandons_an_order_with_no_transaction(self):
		psl = self._psl(gateway_reference="ord1")
		controller = self._controller()
		controller.settings.get_orders_api.return_value.get.return_value = {"transactions": []}

		state, _payload = controller._fetch_remote_state(psl)
		# Fresh and unpaid: the payer may still be on Lyra, and Processing would tell whoever came back
		# from the hosted page that their payment is being confirmed.
		self.assertEqual(state, SessionStates.STARTED)

		psl.db_set("creation", "2020-01-01 00:00:00")
		psl.reload()
		state, _payload = controller._fetch_remote_state(psl)
		self.assertEqual(state, SessionStates.ABANDONED)

	# ---- end to end through the state machine ----------------------------
	def test_process_response_drives_the_session_to_paid(self):
		psl = self._psl(gateway_reference="ord1", amount=50, currency="EUR")
		controller = self._controller()
		decoded = {
			"kr-answer": _payment_answer(
				"ord1",
				[
					{
						"uuid": "txn-uuid",
						"operationType": "DEBIT",
						"status": "PAID",
						"detailedStatus": "AUTHORISED",
						"amount": 5000,
					}
				],
			)
		}

		with patch.object(controller, "_reference_document", return_value=None):
			controller.process_response(psl, decoded, "webhook")

		psl.reload()
		self.assertEqual(psl.status, SessionStates.PAID.value)
		self.assertTrue(psl.terminal)
		# The DEBIT transaction uuid is captured for refunds.
		self.assertEqual(psl.gateway_charge_id, "txn-uuid")

	def test_a_booking_failure_opens_an_issue_through_the_lyra_controller(self):
		"""Drives the base-class settlement guard through a *concrete* controller.

		The guard's helper lives next to Lyra's own ``_raise_settlement_issue`` (about a settlement
		file, not a session). A name collision there would shadow the guard and put every Lyra
		payment back into the swallowed-failure bug, invisibly to the base-class tests.
		"""
		psl = self._psl(gateway_reference="ord1", amount=50, currency="EUR")
		psl.transition(SessionStates.PAID, source="webhook")
		controller = self._controller()

		class _Ref:
			def on_payment_paid(self, _psl):
				raise frappe.ValidationError("Accounting Journal is missing")

		with settlement_in_transaction(), patch.object(
			controller, "_reference_document", return_value=_Ref()
		):
			controller.on_paid(psl)

		psl.reload()
		self.assertEqual(psl.status, SessionStates.PAID.value)
		self.assertFalse(psl.payment_entry)
		self.assertTrue(
			frappe.db.exists(
				"Payment Reconciliation Issue",
				{"payment_session_log": psl.name, "issue_type": "Booking Failure", "status": "Open"},
			)
		)

	# ---- refunds ---------------------------------------------------------
	def test_refund_defaults_to_the_full_session_amount(self):
		psl = self._psl(amount=50.00, currency="EUR", gateway_charge_id="txn-uuid")
		controller = self._controller()
		refund_api = controller.settings.get_transactions_api.return_value

		controller._refund(psl)

		refund_api.cancel_or_refund.assert_called_once()
		args, kwargs = refund_api.cancel_or_refund.call_args
		self.assertEqual(args[0], "txn-uuid")
		self.assertEqual(args[1], 5000)  # 50.00 EUR in minor units
		self.assertEqual(args[2], "EUR")
		self.assertIn("comment", kwargs)

	def test_refund_passes_a_partial_amount_through(self):
		psl = self._psl(amount=50.00, currency="EUR", gateway_charge_id="txn-uuid")
		controller = self._controller()
		refund_api = controller.settings.get_transactions_api.return_value

		controller._refund(psl, amount=20.00)

		self.assertEqual(refund_api.cancel_or_refund.call_args.args[1], 2000)  # 20.00, not the full 5000

	# ---- card on file: registration --------------------------------------
	def _initiate_for(self, payer):
		"""Run _initiate against a payer, and return the body sent to Lyra."""
		controller = self._controller()
		controller.settings.get_charges_api.return_value.create_payment_order.return_value = {
			"paymentURL": "https://lyra.test/pay/xyz"
		}
		tx = TxData(
			amount=50.00,
			currency="EUR",
			reference_doctype="Payment Request",
			reference_docname="PREQ-0001",
		)
		with (
			patch(f"{_MODULE}.get_url", side_effect=lambda u: "https://site.test" + u),
			patch(f"{_MODULE}._payment_request_party", return_value=payer),
		):
			controller._initiate(self._psl(), tx)
		return controller.settings.get_charges_api.return_value.create_payment_order.call_args.args[0]

	def test_initiate_registers_the_card_of_a_subscription_payment(self):
		body = self._initiate_for(
			frappe._dict(party_type="Customer", party="_Test Customer", subscription="SUB-0001")
		)
		self.assertEqual(body["formAction"], "REGISTER_PAY")
		# The alias is bound to this reference, which is what identifies the card later.
		self.assertEqual(body["customer"]["reference"], "_Test Customer")

	def test_initiate_leaves_no_token_behind_on_a_one_off_payment(self):
		body = self._initiate_for(frappe._dict(party_type="Customer", party="_Test Customer"))
		self.assertNotIn("formAction", body)
		self.assertNotIn("reference", body.get("customer") or {})

	def test_capture_records_the_card_token_on_the_session_and_the_customer(self):
		psl = self._psl()
		controller = self._controller()
		payload = {"kr-answer": _payment_answer("ord1", [_debit(paymentMethodToken="tok_abc")])}
		payer = frappe._dict(party_type="Customer", party="_Test Customer", subscription="SUB-0001")

		with patch(f"{_MODULE}._payment_request_party", return_value=payer):
			controller._capture_gateway_ids(psl, payload)

		psl.reload()
		self.assertEqual(psl.gateway_mandate_id, "tok_abc")
		self.assertEqual(psl.gateway_charge_id, "txn-uuid")
		controller.settings.register_card_token.assert_called_once_with("_Test Customer", GATEWAY, "tok_abc")

	def test_capture_ignores_a_replayed_token(self):
		"""A webhook and a poll deliver the same token; the Customer must not be re-saved for each."""
		psl = self._psl()
		controller = self._controller()
		payload = {"kr-answer": _payment_answer("ord1", [_debit(paymentMethodToken="tok_abc")])}
		payer = frappe._dict(party_type="Customer", party="_Test Customer", subscription="SUB-0001")

		with patch(f"{_MODULE}._payment_request_party", return_value=payer):
			controller._capture_gateway_ids(psl, payload)
			psl.reload()
			controller._capture_gateway_ids(psl, payload)

		self.assertEqual(controller.settings.register_card_token.call_count, 1)

	def test_capture_without_a_token_touches_nothing(self):
		psl = self._psl()
		controller = self._controller()

		controller._capture_gateway_ids(psl, {"kr-answer": _payment_answer("ord1", [_debit()])})

		psl.reload()
		self.assertFalse(psl.gateway_mandate_id)
		controller.settings.register_card_token.assert_not_called()

	def test_capture_keeps_no_token_from_a_one_off_payment(self):
		"""A shop set to register systematically hands a token back on one-off payments too. Keeping it
		would enable automatic payments for a customer who never subscribed."""
		psl = self._psl()
		controller = self._controller()
		payload = {"kr-answer": _payment_answer("ord1", [_debit(paymentMethodToken="tok_abc")])}
		payer = frappe._dict(party_type="Customer", party="_Test Customer")

		with patch(f"{_MODULE}._payment_request_party", return_value=payer):
			controller._capture_gateway_ids(psl, payload)

		psl.reload()
		self.assertFalse(psl.gateway_mandate_id)
		controller.settings.register_card_token.assert_not_called()

	def test_capture_keeps_no_token_from_a_refused_payment(self):
		"""_capture_gateway_ids runs before the state is mapped, so a refused REGISTER_PAY reaches it too.
		Its token would offer automatic payments against a card that was never charged."""
		psl = self._psl()
		controller = self._controller()
		payload = {
			"kr-answer": _payment_answer(
				"ord1",
				[_debit(paymentMethodToken="tok_abc", status="UNPAID", detailedStatus="REFUSED")],
				order_status="UNPAID",
			)
		}
		payer = frappe._dict(party_type="Customer", party="_Test Customer", subscription="SUB-0001")

		with patch(f"{_MODULE}._payment_request_party", return_value=payer):
			controller._capture_gateway_ids(psl, payload)

		psl.reload()
		self.assertFalse(psl.gateway_mandate_id)
		controller.settings.register_card_token.assert_not_called()

	def test_payment_request_party_ignores_anything_that_is_not_one(self):
		"""Web-form and portal sessions reference other doctypes; card-on-file must skip them."""
		self.assertEqual(_payment_request_party("User", "Administrator"), {})
		self.assertEqual(_payment_request_party("Payment Request", None), {})

	# ---- card on file: the customer's stored card ------------------------
	def test_register_card_token_upserts_and_is_readable_again(self):
		customer = _test_customer()
		settings = frappe.new_doc("Lyra Settings")

		settings.register_card_token(customer, GATEWAY, "tok_first")
		self.assertEqual(settings.get_registered_card_token(customer, GATEWAY), "tok_first")

		# A replacement card updates the row in place rather than adding a second one.
		settings.register_card_token(customer, GATEWAY, "tok_second")
		self.assertEqual(settings.get_registered_card_token(customer, GATEWAY), "tok_second")
		self.assertEqual(
			frappe.db.count(
				"Payment Gateways References",
				{"parenttype": "Customer", "parent": customer, "payment_gateway": GATEWAY},
			),
			1,
		)

	def test_registered_card_makes_the_payment_immediate(self):
		"""The stored row is what ERPNext reads to decide a payment can be taken without the buyer."""
		from payments.utils.utils import can_make_immediate_payment

		customer = _test_customer()
		frappe.new_doc("Lyra Settings").register_card_token(customer, GATEWAY, "tok_abc")

		payment_request = MagicMock()
		payment_request.payment_gateway = GATEWAY
		payment_request.get_customer.return_value = customer

		self.assertTrue(can_make_immediate_payment(payment_request, frappe.new_doc("Lyra Settings")))

	# ---- card on file: off-session charge --------------------------------
	def _charge(self, controller, transactions, order_status="PAID"):
		controller.settings.get_charges_api.return_value.create_payment.return_value = _payment_answer(
			"ord-renewal", transactions, order_status=order_status
		)
		tx = TxData(amount=50.00, currency="EUR", reference_doctype="User", reference_docname="Administrator")
		with patch.object(controller, "_reference_document", return_value=None):
			return controller.charge_saved_token(tx, "tok_abc")

	def test_charge_saved_token_asks_lyra_for_a_silent_payment(self):
		controller = self._controller()

		reference = self._charge(controller, [_debit(uuid="renewal-uuid")])

		body = controller.settings.get_charges_api.return_value.create_payment.call_args.args[0]
		self.assertEqual(body["formAction"], "SILENT")
		self.assertEqual(body["paymentMethodToken"], "tok_abc")
		self.assertEqual(body["amount"], 5000)
		self.assertEqual(body["currency"], "EUR")
		self.assertEqual(body["orderId"], controller.psl.correlation_id)
		self.assertEqual(reference, "ord-renewal")

	def test_charge_saved_token_settles_the_session_before_returning(self):
		"""Lyra answers with the transaction, so the renewal is booked in the same call — no waiting on
		the IPN or the poller for the Payment Entry."""
		controller = self._controller()

		self._charge(controller, [_debit(uuid="renewal-uuid")])

		controller.psl.reload()
		self.assertEqual(controller.psl.status, SessionStates.PAID.value)
		self.assertTrue(controller.psl.terminal)
		self.assertEqual(controller.psl.flow_type, FlowType.MANDATED_CHARGE.value)
		self.assertEqual(controller.psl.gateway_mandate_id, "tok_abc")
		# A refund acts on this, and a payout item matches a session by it.
		self.assertEqual(controller.psl.gateway_charge_id, "renewal-uuid")

	def test_charge_saved_token_settles_a_decline_as_failed(self):
		"""No buyer is present to re-authenticate, so a refusal is final."""
		controller = self._controller()

		self._charge(controller, [_debit(status="UNPAID", detailedStatus="REFUSED")], order_status="UNPAID")

		controller.psl.reload()
		self.assertEqual(controller.psl.status, SessionStates.FAILED.value)
		self.assertTrue(controller.psl.terminal)

	def test_charge_saved_token_commits_the_session_before_asking_for_money(self):
		"""A timeout propagates out of the caller's transaction. Without a commit first, the session row
		is rolled back with it and a charge Lyra accepted leaves no trace at all."""
		controller = self._controller()
		calls = []

		def time_out(body):
			calls.append("charge")
			raise TimeoutError

		controller.settings.get_charges_api.return_value.create_payment.side_effect = time_out

		tx = TxData(amount=50.00, currency="EUR", reference_doctype="User", reference_docname="Administrator")
		with patch("frappe.db.commit", side_effect=lambda: calls.append("commit")):
			with self.assertRaises(TimeoutError):
				controller.charge_saved_token(tx, "tok_abc")

		self.assertEqual(calls, ["commit", "charge"], "the session must be committed before the charge")
		controller.psl.reload()
		self.assertEqual(controller.psl.status, SessionStates.PROCESSING.value)
		self.assertTrue(controller.psl.next_poll_at)

	def test_charge_saved_token_fails_the_session_when_lyra_rejects_it(self):
		"""Lyra answered, and answered no: there is no transaction to chase, so end it here."""
		controller = self._controller()
		controller.settings.get_charges_api.return_value.create_payment.side_effect = LyraAPIError(
			"Charge/CreatePayment", "PSP_010", "Invalid token"
		)

		tx = TxData(amount=50.00, currency="EUR", reference_doctype="User", reference_docname="Administrator")
		with self.assertRaises(LyraAPIError):
			controller.charge_saved_token(tx, "tok_abc")

		controller.psl.reload()
		self.assertEqual(controller.psl.status, SessionStates.FAILED.value)

	def test_a_second_charge_never_orphans_one_in_flight(self):
		"""Creating a session abandons other open attempts for the reference. For a charge that may
		already have taken money, that would make its notification unbookable."""
		controller = self._controller()
		self._psl(
			flow_type=FlowType.MANDATED_CHARGE.value,
			reference_doctype="User",
			reference_docname="Administrator",
		)

		with self.assertRaises(frappe.ValidationError):
			self._charge(controller, [_debit()])

	def test_a_charge_never_orphans_a_checkout_the_buyer_is_paying(self):
		"""_close_prior_open_attempts does not filter on flow type, so a renewal fired while the buyer is
		on the hosted page would abandon that session — and Abandoned is terminal."""
		controller = self._controller()
		self._psl(
			flow_type=FlowType.CHECKOUT.value,
			reference_doctype="User",
			reference_docname="Administrator",
		)

		with self.assertRaises(frappe.ValidationError):
			self._charge(controller, [_debit()])

	def test_a_mandated_charge_is_never_abandoned_for_want_of_a_transaction(self):
		"""The money may already have moved, so an empty order lookup must escalate, not close it."""
		psl = self._psl(gateway_reference="ord-renewal", flow_type=FlowType.MANDATED_CHARGE.value)
		# insert() stamps `creation` itself, so age it afterwards or the abandon branch is never reached.
		psl.db_set("creation", "2020-01-01 00:00:00")
		psl.reload()
		controller = self._controller()
		controller.settings.get_orders_api.return_value.get.return_value = {"transactions": []}

		state, _payload = controller._fetch_remote_state(psl)

		self.assertEqual(state, SessionStates.PROCESSING)

	def test_refund_without_a_captured_transaction_is_rejected(self):
		psl = self._psl(amount=50.00, currency="EUR")  # no gateway_charge_id
		controller = self._controller()
		with self.assertRaises(frappe.ValidationError):
			controller._refund(psl)
		controller.settings.get_transactions_api.return_value.cancel_or_refund.assert_not_called()

	def test_refund_rejects_a_non_positive_amount(self):
		psl = self._psl(amount=50.00, currency="EUR", gateway_charge_id="txn-uuid")
		controller = self._controller()
		with self.assertRaises(frappe.ValidationError):
			controller._refund(psl, amount=0)
		controller.settings.get_transactions_api.return_value.cancel_or_refund.assert_not_called()

	def test_refund_button_recognises_lyra_as_refund_capable(self):
		"""The generalized Payment Entry refund button lights up for any v2 gateway that overrides
		``_refund`` — Lyra does; a v2 gateway that does not (Stripe) is left on the v1 path."""
		from payments.overrides.payment_entry import _controller_supports_refund

		self.assertTrue(_controller_supports_refund(GATEWAY))

		if not frappe.db.exists("Payment Gateway", "_Test Stripe V2"):
			frappe.get_doc(
				{
					"doctype": "Payment Gateway",
					"gateway": "_Test Stripe V2",
					"gateway_settings": "Stripe Settings",
				}
			).insert(ignore_permissions=True)
		self.assertFalse(_controller_supports_refund("_Test Stripe V2"))

	# ---- payout reconciliation (JRFI): scheduled pull via Dokos Data Hub -
	def _ddh_connection(self, suffix: str = "own") -> str:
		"""Named per test, so rows a previous run left behind cannot widen the sweep's file list."""
		title = f"_Test SFTP {self.id().rsplit('.', 1)[-1][:60]} {suffix}"
		if not frappe.db.exists("DDH Connection", title):
			frappe.get_doc(
				{
					"doctype": "DDH Connection",
					"title": title,
					"host": "sftp.example.invalid",
					"port": 22,
					"username": "john.doe",
					"auth_method": "Password",
					"remote_path": "/log",
					"transport_only": 1,
				}
			).insert(ignore_permissions=True)
		return title

	def _inbound_file(self, status: str = "Captured", connection: str | None = None) -> str:
		"""A real DDH Inbound File row, as DDH's capture stage leaves one on a transport-only connection."""
		file_name = f"{frappe.generate_hash(length=8)}_JRFI_001.csv"
		doc = frappe.get_doc(
			{
				"doctype": "DDH Inbound File",
				"source_doctype": "DDH Connection",
				"source_name": connection or self._ddh_connection(),
				"source_identity": frappe.generate_hash(length=20),
				"file_name": file_name,
				"remote_file_path": f"/log/{file_name}",
				"fetched_at": frappe.utils.now_datetime(),
				"status": status,
			}
		).insert(ignore_permissions=True)
		return doc.name

	def _payout(self, journal_entry: str | None = None) -> str:
		"""Stands in for whatever ``ingest_jrfi`` created — the sweep only reads ``journal_entry`` back."""
		payout = frappe.get_doc(
			{
				"doctype": "Payout",
				"payment_gateway": GATEWAY,
				"gateway_payout_id": f"LYRA COLLECT {frappe.generate_hash(length=8)}",
				"company": _COMPANY,
				"currency": "EUR",
			}
		).insert(ignore_permissions=True)
		if journal_entry:
			payout.db_set("journal_entry", journal_entry)
		return payout.name

	def _status_of(self, inbound_file: str) -> str:
		return frappe.db.get_value("DDH Inbound File", inbound_file, "status")

	def _open_issues_for(self, inbound_file: str) -> list[str]:
		return frappe.get_all(
			"Payment Reconciliation Issue",
			filters={
				"reference_doctype": "DDH Inbound File",
				"reference_docname": inbound_file,
				"status": "Open",
			},
			pluck="name",
		)

	def _open_issues_for_connection(self, connection: str) -> list[str]:
		return frappe.get_all(
			"Payment Reconciliation Issue",
			filters={
				"reference_doctype": "DDH Connection",
				"reference_docname": connection,
				"status": "Open",
			},
			pluck="name",
		)

	def _age_file(self, inbound_file: str, days: int) -> None:
		frappe.db.set_value(
			"DDH Inbound File", inbound_file, "fetched_at", add_to_date(now_datetime(), days=-days)
		)

	@unittest.skipUnless(_CAN_SWEEP, _SWEEP_REQUIREMENTS)
	def test_sync_payouts_without_ddh_connection_leaves_files_alone(self):
		inbound_file = self._inbound_file()

		with _sweep_kept_in_the_test_transaction():
			self._controller().sync_payouts()

		self.assertEqual(self._status_of(inbound_file), "Captured")

	@unittest.skipUnless(_CAN_SWEEP, _SWEEP_REQUIREMENTS)
	def test_sync_payouts_leaves_files_skipped_when_the_accounts_are_not_set(self):
		"""Without a Mode of Payment Account there is nowhere to book, and booking each file anyway
		would turn every wire into a Failed file and its own reconciliation issue. Left Captured they
		queue for the first sweep that has the accounts — which is what lets the connection be created
		enabled before anyone has configured them."""
		inbound_file = self._inbound_file()
		controller = self._controller(_UNFUNDED_GATEWAY, ddh_connection=self._ddh_connection())

		with (
			_patch_file_stream(),
			patch(f"{_MODULE}.ingest_jrfi", return_value={"payout": self._payout(_STAND_IN_JE)}) as ingest,
			_sweep_kept_in_the_test_transaction(),
		):
			controller.sync_payouts()

		ingest.assert_not_called()
		self.assertEqual(self._status_of(inbound_file), "Captured")
		self.assertEqual(self._open_issues_for(inbound_file), [])
		# Nothing raised yet: a fresh file is the documented state between steps 3 and 4 of the setup.
		self.assertEqual(self._open_issues_for_connection(controller.settings.ddh_connection), [])

	@unittest.skipUnless(_CAN_SWEEP, _SWEEP_REQUIREMENTS)
	def test_sync_payouts_opens_an_issue_once_held_files_start_to_age(self):
		"""The hold writes nothing anywhere on its own, so a merchant who never finishes the accounts
		would learn about it only from a panel nobody reopens — while the files it is protecting age
		out of the window in which the pull can still read them."""
		connection = self._ddh_connection()
		inbound_file = self._inbound_file(connection=connection)
		self._age_file(inbound_file, days=3)
		controller = self._controller(_UNFUNDED_GATEWAY, ddh_connection=connection)

		with _sweep_kept_in_the_test_transaction():
			controller.sync_payouts()

		self.assertEqual(self._status_of(inbound_file), "Captured")
		self.assertEqual(len(self._open_issues_for_connection(connection)), 1)

	@unittest.skipUnless(_CAN_SWEEP, _SWEEP_REQUIREMENTS)
	def test_sync_payouts_fails_an_unreadable_file_past_the_plain_window(self):
		"""Lyra serves a journal uncompressed for a week only, so no retry can succeed after that. The
		sweep takes the oldest files first, so left Captured it would block every newer file behind it."""
		inbound_file = self._inbound_file()
		self._age_file(inbound_file, days=_PLAIN_FILE_DAYS + 1)
		controller = self._controller(ddh_connection=self._ddh_connection())

		with (
			_patch_file_stream(error=OSError("no such file")),
			_sweep_kept_in_the_test_transaction(),
		):
			controller.sync_payouts()

		self.assertEqual(self._status_of(inbound_file), "Failed")
		self.assertEqual(len(self._open_issues_for(inbound_file)), 1)

	@unittest.skipUnless(_CAN_SWEEP, _SWEEP_REQUIREMENTS)
	def test_sync_payouts_only_takes_skipped_files_of_its_own_connection(self):
		pending = self._inbound_file()
		someone_elses = self._inbound_file(connection=self._ddh_connection("other"))
		already_mapped = self._inbound_file(status="Completed")
		controller = self._controller(ddh_connection=self._ddh_connection())

		with (
			_patch_file_stream(),
			patch(f"{_MODULE}.ingest_jrfi", return_value={"payout": self._payout(_STAND_IN_JE)}) as ingest,
		):
			with _sweep_kept_in_the_test_transaction():
				controller.sync_payouts()

		self.assertEqual(ingest.call_count, 1)
		self.assertEqual(self._status_of(pending), "Completed")
		self.assertEqual(self._status_of(someone_elses), "Captured")
		self.assertEqual(self._status_of(already_mapped), "Completed")

	@unittest.skipUnless(_CAN_SWEEP, _SWEEP_REQUIREMENTS)
	def test_sync_payouts_books_a_pending_file_and_clears_its_last_error(self):
		inbound_file = self._inbound_file()
		frappe.db.set_value("DDH Inbound File", inbound_file, "error_message", "last night's traceback")
		controller = self._controller(ddh_connection=self._ddh_connection())

		with (
			_patch_file_stream(),
			patch(f"{_MODULE}.ingest_jrfi", return_value={"payout": self._payout(_STAND_IN_JE)}) as ingest,
		):
			with _sweep_kept_in_the_test_transaction():
				controller.sync_payouts()

		ingest.assert_called_once_with(GATEWAY, "raw-jrfi-bytes", submit=True)
		self.assertEqual(self._status_of(inbound_file), "Completed")
		self.assertFalse(frappe.db.get_value("DDH Inbound File", inbound_file, "error_message"))

	@unittest.skipUnless(_CAN_SWEEP, _SWEEP_REQUIREMENTS)
	def test_sync_payouts_fails_a_payout_that_reached_no_journal_entry(self):
		"""``Payout.on_submit`` stamps "Booked" even when ``book_payout_journal_entry`` finds no account
		to post to. Run unattended that would settle a wire with no ledger entry at all, so the sweep
		refuses to call the file done."""
		inbound_file = self._inbound_file()
		controller = self._controller(ddh_connection=self._ddh_connection())

		with (
			_patch_file_stream(),
			patch(f"{_MODULE}.ingest_jrfi", return_value={"payout": self._payout()}),
		):
			with _sweep_kept_in_the_test_transaction():
				controller.sync_payouts()

		self.assertEqual(self._status_of(inbound_file), "Failed")
		self.assertEqual(len(self._open_issues_for(inbound_file)), 1)

	@unittest.skipUnless(_CAN_SWEEP, _SWEEP_REQUIREMENTS)
	def test_sync_payouts_keeps_one_issue_and_refreshes_its_details(self):
		inbound_file = self._inbound_file()
		controller = self._controller(ddh_connection=self._ddh_connection())

		with (
			_patch_file_stream(),
			patch(f"{_MODULE}.ingest_jrfi", side_effect=ValueError("JRFI does not reconcile")),
		):
			with _sweep_kept_in_the_test_transaction():
				controller.sync_payouts()

		# Repaired and retried: DDH puts the file back to Captured, and the next sweep fails anew.
		frappe.db.set_value("DDH Inbound File", inbound_file, "status", "Captured")

		with (
			_patch_file_stream(),
			patch(f"{_MODULE}.ingest_jrfi", side_effect=ValueError("unbalanced journal entry")),
		):
			with _sweep_kept_in_the_test_transaction():
				controller.sync_payouts()

		issues = self._open_issues_for(inbound_file)
		self.assertEqual(len(issues), 1)
		details = frappe.db.get_value("Payment Reconciliation Issue", issues[0], "details")
		self.assertIn("unbalanced journal entry", details)
		self.assertNotIn("JRFI does not reconcile", details)

	@unittest.skipUnless(_CAN_SWEEP, _SWEEP_REQUIREMENTS)
	def test_sync_payouts_leaves_an_unreadable_file_skipped(self):
		"""An SFTP outage is not a bad file: parking it in Failed would take a manual DDH retry to
		clear, while Captured is picked up again by the next nightly sweep on its own."""
		inbound_file = self._inbound_file()
		controller = self._controller(ddh_connection=self._ddh_connection())

		with _patch_file_stream(error=OSError("sftp host unreachable")):
			with _sweep_kept_in_the_test_transaction():
				controller.sync_payouts()

		self.assertEqual(self._status_of(inbound_file), "Captured")
		self.assertEqual(self._open_issues_for(inbound_file), [])

	@unittest.skipUnless(_CAN_SWEEP, _SWEEP_REQUIREMENTS)
	def test_sync_payouts_carries_on_when_one_files_own_handler_blows_up(self):
		"""A stale document or a dropped connection while recording the outcome must not silently end
		the sweep for every file behind it."""
		first = self._inbound_file()
		second = self._inbound_file()
		controller = self._controller(ddh_connection=self._ddh_connection())
		inbound_class = _ddh_inbound_file_class()
		real_set_status = inbound_class.set_status

		def flaky_set_status(self, status, error_message=None):
			if self.name == first:
				raise RuntimeError("stale document")
			return real_set_status(self, status, error_message)

		with (
			_patch_file_stream(),
			patch.object(inbound_class, "set_status", flaky_set_status),
			patch(f"{_MODULE}.ingest_jrfi", return_value={"payout": self._payout(_STAND_IN_JE)}),
		):
			with _sweep_kept_in_the_test_transaction():
				controller.sync_payouts()

		self.assertEqual(self._status_of(first), "Captured")
		self.assertEqual(self._status_of(second), "Completed")

	@unittest.skipUnless(_CAN_SWEEP, _SWEEP_REQUIREMENTS)
	def test_sync_payouts_strips_a_utf8_byte_order_mark(self):
		"""A BOM survives a plain utf-8 decode, and ``parse_jrfi`` then rejects the header row."""
		self._inbound_file()
		controller = self._controller(ddh_connection=self._ddh_connection())

		with (
			_patch_file_stream(content="﻿RECORD_CODE;ORDER_ID".encode()),
			patch(f"{_MODULE}.ingest_jrfi", return_value={"payout": self._payout(_STAND_IN_JE)}) as ingest,
		):
			with _sweep_kept_in_the_test_transaction():
				controller.sync_payouts()

		ingest.assert_called_once_with(GATEWAY, "RECORD_CODE;ORDER_ID", submit=True)

	# ---- settlement pull setup -------------------------------------------
	def _settings(self):
		"""A real Lyra Settings doc — the two settlement-pull methods are doc methods on it.

		Handed back unconfigured every time: the rollback is per class, not per test, so a link one
		test stored would otherwise still be there for the next one.
		"""
		name = "_Test Lyra Config"
		if not frappe.db.exists("Lyra Settings", name):
			frappe.get_doc(
				{
					"doctype": "Lyra Settings",
					"gateway_name": name,
					"shop_id": "12345678",
					"mode": "Test",
					"test_password": PASSWORD,
				}
			).insert(ignore_permissions=True)
		frappe.db.set_value("Lyra Settings", name, "ddh_connection", None)
		return frappe.get_doc("Lyra Settings", name)

	@unittest.skipUnless(_CAN_SWEEP, _SWEEP_REQUIREMENTS)
	def test_configure_settlement_pull_writes_nothing_when_the_test_fails(self):
		"""The SFTP login is proven before anything is written: a wrong credential must not leave a
		half-configured connection behind for the nightly poll to trip over."""
		settings = self._settings()

		with (
			patch.object(
				_ddh_connection_class(), "test_connection", side_effect=OSError("authentication failed")
			),
			self.assertRaises(frappe.ValidationError),
		):
			settings.configure_settlement_pull(
				host="sftp.example.invalid", username="john.doe", password="hunter2"
			)

		self.assertFalse(frappe.db.exists("DDH Connection", f"Lyra settlement — {settings.gateway_name}"))
		self.assertFalse(frappe.db.get_value("Lyra Settings", settings.name, "ddh_connection"))

	@unittest.skipUnless(_CAN_SWEEP, _SWEEP_REQUIREMENTS)
	def test_configure_settlement_pull_refuses_a_password_a_key_connection_would_ignore(self):
		"""``_open_sftp_client`` branches on ``auth_method``: the SFTP test would pass on the key and the
		password would be stored but never used, reporting a rotation that did not happen."""
		settings = self._settings()
		connection = self._ddh_connection()
		frappe.db.set_value("DDH Connection", connection, "auth_method", "SSH Key")
		frappe.db.set_value("Lyra Settings", settings.name, "ddh_connection", connection)

		with self.assertRaises(frappe.ValidationError):
			settings.configure_settlement_pull(
				host="sftp.example.invalid", username="john.doe", password="hunter2"
			)

	@unittest.skipUnless(_CAN_SWEEP, _SWEEP_REQUIREMENTS)
	def test_settlement_pull_status_reports_an_unconfigured_gateway(self):
		status = self._settings()._settlement_pull_status()

		self.assertTrue(status["ddh_installed"])
		self.assertIsNone(status["connection"])
		self.assertEqual(status["signals"], [])
		# The dialog opens on Lyra's own SFTP server rather than an empty field.
		self.assertTrue(status["host"])

	@unittest.skipUnless(_CAN_SWEEP, _SWEEP_REQUIREMENTS)
	def test_settlement_pull_status_reads_every_health_signal(self):
		"""Each signal is a query against a DDH or payments table, so a renamed field would silently
		turn the panel green. This settings doc has no Mode of Payment Account, which is the one signal
		expected to be red."""
		settings = self._settings()
		self._inbound_file()
		# The stored link, not the in-memory one: `_linked_connection` deliberately ignores `self`.
		frappe.db.set_value("Lyra Settings", settings.name, "ddh_connection", self._ddh_connection())

		signals = settings._settlement_pull_status()["signals"]

		# Read positionally: the labels are translated, and the test site's language is not ours to fix.
		self.assertEqual(len(signals), 6)
		self.assertTrue(all(signal["label"] and signal["detail"] for signal in signals))
		enabled, last_poll, no_mapping, waiting, accounts, failed = signals
		self.assertTrue(enabled["ok"])
		self.assertFalse(last_poll["ok"])  # the fixture connection has never been polled
		self.assertTrue(no_mapping["ok"])
		self.assertTrue(waiting["ok"])  # one file, fetched just now
		self.assertFalse(accounts["ok"])
		self.assertTrue(failed["ok"])
		self.assertIsNone(accounts["link"])  # a red row without anywhere to send the operator

	@unittest.skipUnless(_CAN_SWEEP, _SWEEP_REQUIREMENTS)
	def test_failed_files_signal_links_to_the_open_reconciliation_issues(self):
		settings = self._settings()
		gateway = f"Lyra-{settings.gateway_name}"
		inbound = self._inbound_file(status="Failed")
		frappe.db.set_value("Lyra Settings", settings.name, "ddh_connection", self._ddh_connection())
		frappe.get_doc(
			{
				"doctype": "Payment Reconciliation Issue",
				"issue_type": "Other",
				"status": "Open",
				"details": "Could not be booked",
				"reference_doctype": "DDH Inbound File",
				"reference_docname": inbound,
				"payment_gateway": gateway,
			}
		).insert(ignore_permissions=True)
		# The rollback is per class, so an issue against the panel's own gateway would otherwise turn
		# the Failed files signal red for every later test that reads it.
		self.addCleanup(frappe.db.delete, "Payment Reconciliation Issue", {"payment_gateway": gateway})

		failed = settings._settlement_pull_status()["signals"][-1]

		self.assertFalse(failed["ok"])
		self.assertIn("payment-reconciliation-issue", failed["link"]["href"])
		# Scoped, or the link lands on every gateway's issues and on ones already resolved.
		self.assertIn(f"payment_gateway={quote(gateway)}", failed["link"]["href"])
		self.assertIn("status=Open", failed["link"]["href"])

	@unittest.skipUnless(_CAN_SWEEP, _SWEEP_REQUIREMENTS)
	def test_files_waiting_signal_links_to_them_while_the_row_is_still_green(self):
		"""A file waiting a few hours is healthy, not a fault — but it is still the one thing on the
		panel an operator would want to open, so the link outlives the green pill."""
		settings = self._settings()
		connection = self._ddh_connection()
		self._inbound_file(connection=connection)
		frappe.db.set_value("Lyra Settings", settings.name, "ddh_connection", connection)

		waiting = settings._settlement_pull_status()["signals"][3]

		self.assertTrue(waiting["ok"])
		self.assertIn("ddh-inbound-file", waiting["link"]["href"])
		# Scoped to this connection, or the link lands on every gateway's feed.
		self.assertIn(f"source_name={quote(connection)}", waiting["link"]["href"])
		self.assertIn("status=Captured", waiting["link"]["href"])

	@unittest.skipUnless(_COMPANY, "no Company on this site")
	def test_ingest_jrfi_submits_a_draft_left_by_an_earlier_manual_import(self):
		"""The manual button stages a draft (``submit=False``); the scheduled sweep has to finish it
		rather than read the existing row as an already-settled wire."""
		wire = f"LYRA COLLECT {frappe.generate_hash(length=8)}"
		draft = frappe.get_doc(
			{
				"doctype": "Payout",
				"payment_gateway": GATEWAY,
				"gateway_payout_id": wire,
				"company": _COMPANY,
				"currency": "EUR",
			}
		).insert(ignore_permissions=True)

		with (
			patch(f"{_PARSER}.parse_jrfi", return_value={"gateway_payout_id": wire}),
			patch(f"{_PARSER}.assert_settlement_reconciles"),
			patch("payments.payouts.create_payout_from_data", return_value=draft.name),
		):
			ingest_jrfi(GATEWAY, "a file that parses", submit=True)

		draft.reload()
		self.assertEqual(draft.docstatus, 1)


class _StubShop:
	"""Just enough Lyra Settings for the HTTP client to build a request."""

	api_base_url = "https://api.lyra.test"

	def get_shop_id(self):
		return "12345678"

	def get_api_password(self):
		return PASSWORD


class TestLyraOrdersAPI(FrappeTestCase):
	def _order_get(self, response):
		"""Call Order/Get against a canned Lyra envelope, reporting whether it was logged as a failure."""
		with (
			patch(f"{_API_BASE}.make_post_request", return_value=response),
			patch("frappe.log_error") as log_error,
		):
			try:
				return LyraOrdersAPI(_StubShop()).get("ord1"), log_error
			except LyraAPIError:
				return None, log_error

	def test_an_order_nobody_has_paid_reads_as_an_order_with_no_transactions(self):
		"""Order/Get answers PSP_010, not an empty order, until someone has actually paid.

		Letting that answer raise aborted every poll of an unpaid order: the session never left
		Started, and the return page read that as a payment still being confirmed.
		"""
		answer, log_error = self._order_get(
			{"status": "ERROR", "answer": {"errorCode": "PSP_010", "errorMessage": "transaction not found"}}
		)

		self.assertEqual(answer, {})
		# A buyer abandoning a checkout is an ordinary event; filing one as an error per poll buries
		# the Lyra failures nobody is expecting.
		log_error.assert_not_called()

	def test_any_other_error_still_raises_and_is_logged(self):
		answer, log_error = self._order_get(
			{"status": "ERROR", "answer": {"errorCode": "INT_905", "errorMessage": "internal error"}}
		)

		self.assertIsNone(answer)
		log_error.assert_called_once()

	def test_a_paid_order_comes_back_with_its_transactions(self):
		answer, _log_error = self._order_get({"status": "SUCCESS", "answer": {"transactions": [_debit()]}})

		self.assertEqual(len(answer["transactions"]), 1)

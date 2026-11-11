# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_to_date, get_datetime, now_datetime
from frappe.utils.logging import get_log_db

from payments.controllers import PaymentController
from payments.tests.utils import settlement_in_transaction
from payments.types import RemoteServerInitiationPayload, SessionStates

TEST_GATEWAY = "_Test V2 Gateway"


class _FakeController(PaymentController):
	"""Minimal in-memory gateway adapter for exercising the base orchestration."""

	def _initiate(self, psl, tx_data):
		return RemoteServerInitiationPayload(gateway_reference="gw_ref_123", raw={"ok": True})

	def _start(self, psl):
		return "https://example.test/checkout"

	def _map_remote_state(self, decoded):
		return SessionStates((decoded or {}).get("state", "Processing"))

	def _render_failure_message(self, psl):
		return "declined"


class _FormBodyController(_FakeController):
	"""A gateway whose notifications are form-encoded rather than JSON (like Lyra's IPN)."""

	seen_decoded = None

	def _decode_webhook_body(self, raw_body):
		from urllib.parse import parse_qs

		return {k: v[0] for k, v in parse_qs(raw_body or "").items()}

	def find_session_log(self, decoded):
		type(self).seen_decoded = decoded
		return None


class _SettledController(_FakeController):
	"""A gateway that answers 'paid' when polled, without ever sending a webhook."""

	def _fetch_remote_state(self, psl):
		return SessionStates.PAID, {"state": "Paid"}


def _fake_for_gateway(gateway):
	return _FakeController(gateway, settings=None)


class TestPaymentControllerAndV2Detection(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not frappe.db.exists("Payment Gateway", TEST_GATEWAY):
			# Use a settings doctype with NO registered v2 controller (Razorpay stays v1) so this
			# gateway is v1 by default; Stripe Settings is now registered and would read as v2.
			frappe.get_doc(
				{
					"doctype": "Payment Gateway",
					"gateway": TEST_GATEWAY,
					"gateway_settings": "Razorpay Settings",
				}
			).insert(ignore_permissions=True)

	def setUp(self):
		frappe.db.delete("Payment Reconciliation Issue")
		frappe.db.delete("Payment Session Log Line")
		frappe.db.delete("Payment Session Log")

	def make_paid_session(self):
		psl = frappe.new_doc("Payment Session Log")
		psl.payment_gateway = TEST_GATEWAY
		psl.reference_doctype = "User"
		psl.reference_docname = "Administrator"
		psl.insert(ignore_permissions=True)
		psl.transition("Paid")
		return psl

	# ---- is_v2_gateway --------------------------------------------------
	def test_is_v2_gateway_false_for_empty(self):
		from payments.utils import is_v2_gateway

		self.assertFalse(is_v2_gateway(None))
		self.assertFalse(is_v2_gateway(""))

	def test_is_v2_gateway_false_without_registered_controller(self):
		from payments.utils import is_v2_gateway

		# No payment_v2_controllers hook entry exists yet, so every real gateway is still v1.
		self.assertFalse(is_v2_gateway(TEST_GATEWAY))

	def test_is_v2_gateway_true_when_controller_registered(self):
		from payments.utils import is_v2_gateway

		with patch("frappe.get_hooks", return_value={"Razorpay Settings": ["some.dotted.Controller"]}):
			self.assertTrue(is_v2_gateway(TEST_GATEWAY))

	# ---- initiate / get_payment_url ------------------------------------
	def test_initiate_creates_session_log(self):
		tx_data = frappe._dict(
			{
				"amount": 100.0,
				"currency": "EUR",
				"reference_doctype": "User",
				"reference_docname": "Administrator",
				"payer_contact": {},
				"payer_address": {},
				"loyalty_points": None,
				"discount_amount": None,
			}
		)
		with patch.object(PaymentController, "for_gateway", staticmethod(_fake_for_gateway)):
			controller, psl_name = PaymentController.initiate(tx_data, TEST_GATEWAY)

		psl = frappe.get_doc("Payment Session Log", psl_name)
		self.assertEqual(psl.status, "Initiated")
		self.assertEqual(psl.gateway_reference, "gw_ref_123")
		self.assertEqual(psl.amount, 100.0)
		self.assertEqual(psl.currency, "EUR")
		self.assertTrue(psl.correlation_id)

		with patch.object(PaymentController, "for_gateway", staticmethod(_fake_for_gateway)):
			url = PaymentController.get_payment_url(psl_name)
		self.assertEqual(url, "https://example.test/checkout")
		psl.reload()
		self.assertEqual(psl.status, "Started")

	# ---- reconciler pickup ----------------------------------------------
	def test_never_polled_session_is_due_immediately(self):
		"""A hosted-redirect session settles on the poller alone, with no next_poll_at ever set.

		The buyer never comes back (Lyra leaves them on its own confirmation page behind a manual
		'return to shop' button) and no webhook arrives, so the reconciler is the only thing left that
		can settle it — and nothing seeds ``next_poll_at`` before it first runs.

		What makes that safe is not obvious and is worth pinning: ``poll_pending_sessions`` filters
		through ``frappe.get_all``, which wraps a Datetime comparison in ``IFNULL(field, '0001-01-01')``,
		so a session that has never been polled reads as due rather than being skipped. A rewrite of
		that filter onto raw ``frappe.qb`` would silently drop every un-polled session — which means
		losing exactly the payments the reconciler exists to catch.
		"""
		from payments.reconcile import poll_pending_sessions

		tx_data = frappe._dict(
			{"amount": 100.0, "currency": "EUR", "reference_doctype": None, "reference_docname": None}
		)
		with patch.object(
			PaymentController, "for_gateway", staticmethod(lambda gw: _SettledController(gw, settings=None))
		):
			_, psl_name = PaymentController.initiate(tx_data, TEST_GATEWAY)
			PaymentController.get_payment_url(psl_name)

			self.assertIsNone(frappe.db.get_value("Payment Session Log", psl_name, "next_poll_at"))
			poll_pending_sessions()

		psl = frappe.get_doc("Payment Session Log", psl_name)
		self.assertEqual(psl.status, "Paid")
		self.assertTrue(psl.terminal)

	def test_one_failing_session_does_not_abort_the_batch(self):
		"""A session that blows up must not stop the reconciler from settling the rest.

		Only the gateway round-trip inside ``_reconcile_one`` is guarded, so a row that raises anywhere
		else used to propagate out of the loop. Sessions come back newest-first, which puts every older
		session behind the failure — they would go unreconciled for as long as the bad row kept failing.

		The failure must also leave nothing half-written behind and must back the bad row off its
		schedule, or it is re-selected on every tick forever.
		"""
		from payments import reconcile

		tx_data = frappe._dict(
			{"amount": 100.0, "currency": "EUR", "reference_doctype": None, "reference_docname": None}
		)
		with patch.object(
			PaymentController, "for_gateway", staticmethod(lambda gw: _SettledController(gw, settings=None))
		):
			names = []
			for _ in range(2):
				_, psl_name = PaymentController.initiate(tx_data, TEST_GATEWAY)
				PaymentController.get_payment_url(psl_name)
				names.append(psl_name)

			attempted = []
			real_reconcile_one = reconcile._reconcile_one

			def _write_then_explode(name):
				attempted.append(name)
				if len(attempted) == 1:
					# Stand in for an escalation that dies partway through, after its first write.
					frappe.db.set_value("Payment Session Log", name, "escalated", 1)
					raise RuntimeError("this session cannot be read")
				real_reconcile_one(name)

			with patch.object(reconcile, "_reconcile_one", _write_then_explode):
				reconcile.poll_pending_sessions()

		self.assertEqual(len(attempted), 2)

		failed, settled = attempted
		self.assertEqual(frappe.db.get_value("Payment Session Log", settled, "status"), "Paid")
		self.assertNotEqual(frappe.db.get_value("Payment Session Log", failed, "status"), "Paid")
		# The partial write is gone, and the row is off the schedule rather than due again immediately.
		self.assertEqual(frappe.db.get_value("Payment Session Log", failed, "escalated"), 0)
		self.assertGreater(
			get_datetime(frappe.db.get_value("Payment Session Log", failed, "next_poll_at")), now_datetime()
		)

	# ---- single Payment Entry guard ------------------------------------
	def test_on_paid_creates_payment_entry_only_once(self):
		psl = self.make_paid_session()
		controller = _FakeController(TEST_GATEWAY, settings=None)

		calls = {"n": 0}

		class _Ref:
			def on_payment_paid(self, _psl):
				calls["n"] += 1
				return "PE-TEST-0001"

		with settlement_in_transaction(), patch.object(
			controller, "_reference_document", return_value=_Ref()
		):
			controller.on_paid(psl)
			psl.reload()
			self.assertEqual(psl.payment_entry, "PE-TEST-0001")
			# Second delivery (e.g. webhook after redirect) must not create another PE.
			controller.on_paid(psl)

		self.assertEqual(calls["n"], 1)

	# ---- settlement side-effect isolation (#33) ------------------------
	def test_booking_failure_keeps_the_paid_state_and_raises_an_issue(self):
		"""A Payment Entry that cannot be booked must not undo Paid, nor vanish into an Error Log."""
		psl = self.make_paid_session()
		controller = _FakeController(TEST_GATEWAY, settings=None)

		class _Ref:
			def on_payment_paid(self, _psl):
				# What the real chain raises when Payment Entry.submit() hits an unmapped journal.
				raise frappe.ValidationError("Accounting Journal is missing")

		with settlement_in_transaction(), patch.object(
			controller, "_reference_document", return_value=_Ref()
		):
			proceeded = controller.on_paid(psl)
			# A redelivery of the same event must not pile up a second issue for one payment.
			controller.on_paid(psl)

		psl.reload()
		self.assertEqual(psl.status, SessionStates.PAID.value)
		self.assertFalse(psl.payment_entry)
		# The payer did pay, so they are still sent on to the success page.
		self.assertEqual(proceeded.redirect_to, "/payment-success")

		issues = frappe.get_all(
			"Payment Reconciliation Issue",
			filters={"payment_session_log": psl.name, "status": "Open"},
			fields=["issue_type", "details", "error_log", "reference_docname"],
		)
		self.assertEqual(len(issues), 1)
		self.assertEqual(issues[0].issue_type, "Booking Failure")
		self.assertEqual(issues[0].reference_docname, "Administrator")
		self.assertIn("Accounting Journal is missing", issues[0].details)
		self.assertTrue(get_log_db().exists("Error Log", issues[0].error_log))

	def test_a_later_delivery_that_books_the_payment_resolves_the_issue(self):
		"""Otherwise an operator books by hand a payment the retry already put in the books."""
		psl = self.make_paid_session()
		controller = _FakeController(TEST_GATEWAY, settings=None)

		class _FailingRef:
			def on_payment_paid(self, _psl):
				raise frappe.ValidationError("Accounting Journal is missing")

		class _WorkingRef:
			def on_payment_paid(self, _psl):
				return "PE-TEST-0002"

		with settlement_in_transaction():
			with patch.object(controller, "_reference_document", return_value=_FailingRef()):
				controller.on_paid(psl)
			with patch.object(controller, "_reference_document", return_value=_WorkingRef()):
				controller.on_paid(psl)

		psl.reload()
		self.assertEqual(psl.payment_entry, "PE-TEST-0002")
		self.assertFalse(
			frappe.db.exists(
				"Payment Reconciliation Issue",
				{"payment_session_log": psl.name, "issue_type": "Booking Failure", "status": "Open"},
			)
		)

	# ---- failed booking retry (#51) ------------------------------------
	def _fail_booking(self, psl, controller):
		class _FailingRef:
			def on_payment_paid(self, _psl):
				raise frappe.ValidationError("Accounting Journal is missing")

		with patch.object(controller, "_reference_document", return_value=_FailingRef()):
			controller.on_paid(psl)

	def _make_retry_due(self, psl):
		frappe.db.set_value(
			"Payment Session Log", psl.name, "next_poll_at", add_to_date(now_datetime(), minutes=-1)
		)

	def _run_retry(self, controller, ref):
		from payments import reconcile

		with (
			patch.object(PaymentController, "for_gateway", return_value=controller),
			patch.object(controller, "_reference_document", return_value=ref),
		):
			reconcile.retry_failed_bookings()

	def _open_booking_issue(self, psl):
		return frappe.db.get_value(
			"Payment Reconciliation Issue",
			{"payment_session_log": psl.name, "issue_type": "Booking Failure", "status": "Open"},
		)

	def test_failed_booking_is_retried_once_the_cause_is_fixed(self):
		"""The poller skips paid sessions, so without a retry the payment is never booked."""
		psl = self.make_paid_session()
		controller = _FakeController(TEST_GATEWAY, settings=None)

		class _WorkingRef:
			def on_payment_paid(self, _psl):
				return "PE-TEST-0051"

		with settlement_in_transaction():
			self._fail_booking(psl, controller)
			psl.reload()
			self.assertTrue(psl.next_poll_at, "a failed booking must schedule a retry")
			self.assertEqual(psl.poll_attempts, 1)

			# Not due yet: nothing happens.
			self._run_retry(controller, _WorkingRef())
			psl.reload()
			self.assertFalse(psl.payment_entry)

			self._make_retry_due(psl)
			self._run_retry(controller, _WorkingRef())

		psl.reload()
		self.assertEqual(psl.payment_entry, "PE-TEST-0051")
		self.assertFalse(psl.next_poll_at)
		self.assertFalse(self._open_booking_issue(psl))

	def test_a_booking_that_keeps_failing_backs_off_then_stops(self):
		psl = self.make_paid_session()
		controller = _FakeController(TEST_GATEWAY, settings=None)
		calls = {"n": 0}

		class _FailingRef:
			def on_payment_paid(self, _psl):
				calls["n"] += 1
				raise frappe.ValidationError("Accounting Journal is missing")

		with settlement_in_transaction():
			self._fail_booking(psl, controller)
			self._make_retry_due(psl)
			self._run_retry(controller, _FailingRef())
			psl.reload()
			self.assertEqual(calls["n"], 1)
			self.assertEqual(psl.poll_attempts, 2)
			self.assertGreater(get_datetime(psl.next_poll_at), now_datetime())

			# Past the retry window, the issue is left for an operator and the retries stop.
			issue = self._open_booking_issue(psl)
			frappe.db.set_value(
				"Payment Reconciliation Issue",
				issue,
				"creation",
				add_to_date(now_datetime(), days=-8),
				update_modified=False,
			)
			self._make_retry_due(psl)
			self._run_retry(controller, _FailingRef())

		psl.reload()
		self.assertEqual(calls["n"], 1)
		self.assertFalse(psl.next_poll_at)
		self.assertTrue(self._open_booking_issue(psl))

	def test_no_retry_once_the_issue_is_resolved_by_hand(self):
		"""Resolving the issue says "booked by hand": a retry would book the payment twice."""
		psl = self.make_paid_session()
		controller = _FakeController(TEST_GATEWAY, settings=None)
		calls = {"n": 0}

		class _WorkingRef:
			def on_payment_paid(self, _psl):
				calls["n"] += 1
				return "PE-TEST-0052"

		with settlement_in_transaction():
			self._fail_booking(psl, controller)
			frappe.db.set_value(
				"Payment Reconciliation Issue", self._open_booking_issue(psl), "status", "Resolved"
			)
			self._make_retry_due(psl)
			self._run_retry(controller, _WorkingRef())

		self.assertEqual(calls["n"], 0)

	def _unbooked_session(self, *, days_ago=0, issue_status="Open", payment_entry=None):
		# No reference document: several paid sessions for one reference would be refused.
		psl = frappe.new_doc("Payment Session Log")
		psl.payment_gateway = TEST_GATEWAY
		psl.insert(ignore_permissions=True)
		psl.transition("Paid")
		if payment_entry:
			frappe.db.set_value("Payment Session Log", psl.name, "payment_entry", payment_entry)
		issue = frappe.get_doc(
			{
				"doctype": "Payment Reconciliation Issue",
				"issue_type": "Booking Failure",
				"status": issue_status,
				"payment_session_log": psl.name,
				"details": "Accounting Journal is missing",
			}
		).insert(ignore_permissions=True)
		frappe.db.set_value(
			"Payment Reconciliation Issue",
			issue.name,
			"creation",
			add_to_date(now_datetime(), days=-days_ago),
			update_modified=False,
		)
		return psl

	def test_patch_schedules_the_failed_bookings_still_inside_the_retry_window(self):
		"""Sessions that failed before the retry existed have no next_poll_at: the patch sets it."""
		from payments.patches.v2_0 import schedule_failed_booking_retries

		recent = self._unbooked_session(days_ago=2)
		too_old = self._unbooked_session(days_ago=8)
		booked = self._unbooked_session(days_ago=2, payment_entry="PE-TEST-0053")
		resolved = self._unbooked_session(days_ago=2, issue_status="Resolved")

		scheduled, not_retried = schedule_failed_booking_retries.execute()

		self.assertEqual(scheduled, [recent.name])
		self.assertEqual(not_retried, [too_old.name])
		for psl in (recent, too_old, booked, resolved):
			psl.reload()
		self.assertTrue(recent.next_poll_at)
		self.assertLessEqual(get_datetime(recent.next_poll_at), now_datetime())
		self.assertFalse(too_old.next_poll_at)
		self.assertFalse(booked.next_poll_at)
		self.assertFalse(resolved.next_poll_at)

	def test_redelivered_event_of_an_unbooked_payment_is_processed_again(self):
		"""Resending the event from the gateway dashboard must book the payment, not be a duplicate."""
		from payments import webhooks

		psl = self.make_paid_session()
		controller = _FakeController(TEST_GATEWAY, settings=None)
		controller._verify_webhook_signature = lambda request: True
		event_id = f"evt_{frappe.generate_hash(length=10)}"
		controller._parse_webhook_event = lambda request: (event_id, "gw_ref_123", {})

		frappe.get_doc(
			{
				"doctype": "Payment Webhook Log",
				"gateway": TEST_GATEWAY,
				"event_id": event_id,
				"status": "Processed",
				"payment_session_log": psl.name,
			}
		).insert(ignore_permissions=True)

		request = MagicMock()
		request.headers = {}
		request.get_data.side_effect = lambda as_text=False: "{}" if as_text else b"{}"

		def deliver():
			with (
				patch.object(PaymentController, "for_gateway", return_value=controller),
				patch("frappe.request", request),
				patch("frappe.enqueue"),
			):
				return webhooks.handle(TEST_GATEWAY)

		with settlement_in_transaction():
			# Booked fine: a redelivery is a plain duplicate.
			self.assertEqual(deliver()["status"], "duplicate")

			self._fail_booking(psl, controller)
			self.assertEqual(deliver()["status"], "queued")

	def test_failed_notification_failure_also_raises_an_issue(self):
		"""``on_failed`` gets the same guard: a raising reference document is not a silent loss."""
		psl = self.make_paid_session()
		controller = _FakeController(TEST_GATEWAY, settings=None)

		class _Ref:
			def on_payment_failed(self, _psl):
				raise RuntimeError("reference document blew up")

		with settlement_in_transaction(), patch.object(
			controller, "_reference_document", return_value=_Ref()
		):
			controller.on_failed(psl)

		self.assertTrue(
			frappe.db.exists(
				"Payment Reconciliation Issue",
				{
					"payment_session_log": psl.name,
					# Not the "Other" bucket the gateways raise chargebacks under.
					"issue_type": "Notification Failure",
					"status": "Open",
				},
			)
		)

	# ---- webhook body decoding seam ------------------------------------
	def test_decode_webhook_body_defaults_to_json(self):
		controller = _FakeController(TEST_GATEWAY, settings=None)
		self.assertEqual(controller._decode_webhook_body('{"a": 1}'), {"a": 1})
		# Empty / missing bodies decode to an empty object rather than raising.
		self.assertEqual(controller._decode_webhook_body(""), {})
		self.assertEqual(controller._decode_webhook_body(None), {})

	def test_process_uses_controller_decode_for_non_json_body(self):
		"""``process`` must decode through the controller, not a hard-coded JSON parse.

		A form-encoded body (Lyra's IPN shape) would make ``frappe.parse_json`` raise; the seam lets
		the gateway decode it. This guards the ``webhooks.process`` change against regressing to a
		hard-coded ``frappe.parse_json(raw_body)``.
		"""
		from payments import webhooks

		_FormBodyController.seen_decoded = None
		log = frappe.get_doc(
			{
				"doctype": "Payment Webhook Log",
				"gateway": TEST_GATEWAY,
				"status": "Received",
				"raw_body": "kr-answer=%7B%22orderStatus%22%3A%22PAID%22%7D&kr-hash=abc123",
			}
		).insert(ignore_permissions=True)

		with patch.object(
			PaymentController, "for_gateway", staticmethod(lambda gw: _FormBodyController(gw, settings=None))
		):
			webhooks.process(log.name)

		self.assertEqual(
			_FormBodyController.seen_decoded,
			{"kr-answer": '{"orderStatus":"PAID"}', "kr-hash": "abc123"},
		)

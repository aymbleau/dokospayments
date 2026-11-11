# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

import frappe
from frappe.tests.utils import FrappeTestCase


def _make_psl(reference_doctype=None, reference_docname=None):
	psl = frappe.new_doc("Payment Session Log")
	psl.reference_doctype = reference_doctype
	psl.reference_docname = reference_docname
	psl.insert(ignore_permissions=True)
	return psl


class TestPaymentSessionLog(FrappeTestCase):
	def setUp(self):
		# Ensure a clean slate regardless of cross-test rollback granularity.
		frappe.db.delete("Payment Session Log Line")
		frappe.db.delete("Payment Session Log")

	def test_correlation_id_and_default_state(self):
		psl = _make_psl()
		self.assertTrue(psl.correlation_id)
		self.assertEqual(psl.status, "Created")
		self.assertFalse(psl.terminal)

	def test_forward_transitions_and_terminal(self):
		psl = _make_psl()
		self.assertTrue(psl.transition("Initiated"))
		self.assertTrue(psl.transition("Processing"))
		self.assertTrue(psl.transition("Paid"))
		self.assertEqual(psl.status, "Paid")
		self.assertTrue(psl.terminal)
		# one log line recorded per applied transition (plus the rejected/re-asserted ones)
		self.assertGreaterEqual(len(psl.loglines), 3)

	def test_idempotent_reassertion_records_but_does_not_change(self):
		psl = _make_psl()
		psl.transition("Paid")
		lines_before = len(psl.loglines)
		changed = psl.transition("Paid")
		self.assertFalse(changed)
		self.assertEqual(psl.status, "Paid")
		# still records a log line (audit of the duplicate delivery)
		self.assertEqual(len(psl.loglines), lines_before + 1)

	def test_out_of_order_delivery_is_absorbed(self):
		"""A late 'Processing' arriving after 'Paid' must not regress the state."""
		psl = _make_psl()
		psl.transition("Paid")
		changed = psl.transition("Processing")
		self.assertFalse(changed)
		self.assertEqual(psl.status, "Paid")

	def test_rejected_transition_from_terminal(self):
		psl = _make_psl()
		psl.transition("Failed")
		self.assertTrue(psl.terminal)
		self.assertFalse(psl.transition("Processing"))
		self.assertFalse(psl.transition("Refunded"))
		self.assertEqual(psl.status, "Failed")

	def test_a_closed_attempt_still_accepts_a_payment(self):
		"""Failed, Error and Abandoned are our conclusions, not the gateway's: a payer can still pay a
		Checkout page after a declined card, or pay from the e-mailed link once the session was swept.
		Refusing the payment there left money taken with nothing booked."""
		for closed in ("Failed", "Error", "Abandoned"):
			psl = _make_psl()
			psl.transition(closed)
			self.assertTrue(psl.transition("Paid"), closed)
			self.assertEqual(psl.status, "Paid")
			self.assertTrue(psl.terminal)
			self.assertIn(closed, psl.loglines[-1].message)

	def test_refund_after_paid_allowed(self):
		psl = _make_psl()
		psl.transition("Paid")
		self.assertTrue(psl.transition("Refunded"))
		self.assertEqual(psl.status, "Refunded")

	def test_random_permutations_are_deterministic_and_monotonic(self):
		"""Feeding a permutation of a valid event set never regresses rank and is deterministic."""
		from payments.payments.doctype.payment_session_log.payment_session_log import PaymentSessionLog

		# A few fixed permutations (no RNG in tests) including duplicates and reordering.
		for perm in (
			["Initiated", "Started", "Processing", "Paid"],
			["Paid", "Processing", "Started", "Initiated"],
			["Processing", "Paid", "Paid", "Started"],
			["Started", "Started", "Paid", "Initiated", "Processing"],
		):
			psl = _make_psl()
			last_rank = PaymentSessionLog.state_rank("Created")
			for ev in perm:
				psl.transition(ev)
				self.assertGreaterEqual(PaymentSessionLog.state_rank(psl.status), last_rank)
				last_rank = PaymentSessionLog.state_rank(psl.status)
			# Any permutation containing Paid ends at Paid (the max-rank event present).
			self.assertEqual(psl.status, "Paid")

	def test_close_prior_open_attempts(self):
		p1 = _make_psl("User", "Administrator")
		p2 = _make_psl("User", "Administrator")
		p1.reload()
		self.assertEqual(p1.status, "Abandoned")
		self.assertTrue(p1.terminal)
		self.assertEqual(p2.status, "Created")

	def test_block_if_already_paid(self):
		p1 = _make_psl("User", "Administrator")
		p1.transition("Paid")
		with self.assertRaises(frappe.ValidationError):
			_make_psl("User", "Administrator")

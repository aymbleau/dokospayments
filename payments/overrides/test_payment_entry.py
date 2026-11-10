import traceback
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from payments.overrides.payment_entry import PaymentRefund, refund_payment
from payments.payment_gateways.doctype.lyra_settings.lyra_controller import LyraController
from payments.tests.utils import PaymentsTestSuite

MODULE = "payments.overrides.payment_entry"


class TestRefundPaymentPermissions(PaymentsTestSuite):
	"""Refund authorization must happen before any gateway or accounting work."""

	def test_write_permission_is_required_before_initializing_a_refund(self):
		payment_entry = MagicMock()
		payment_entry.check_permission.side_effect = frappe.PermissionError
		with (
			patch(f"{MODULE}.frappe.get_doc", return_value=payment_entry) as get_doc,
			patch(f"{MODULE}.PaymentRefund") as payment_refund,
		):
			with self.assertRaises(frappe.PermissionError):
				refund_payment(frappe.as_json({"name": "ACC-PAY-TEST-0001"}))

		get_doc.assert_called_once_with("Payment Entry", "ACC-PAY-TEST-0001")
		payment_entry.check_permission.assert_called_once_with("write")
		payment_entry.as_dict.assert_not_called()
		payment_refund.assert_not_called()

	def test_authorized_refund_uses_only_stored_payment_data(self):
		payment_entry = self._payment_entry()
		payloads = [
			{"name": payment_entry.name},
			{
				"name": payment_entry.name,
				"doctype": "Sales Invoice",
				"payment_request": "PR-OTHER",
				"reference_no": "paym_other",
				"paid_amount": 999,
				"total_allocated_amount": 999,
				"references": [],
			},
		]
		for payload in payloads:
			refund = MagicMock()
			with (
				self.subTest(payload=payload),
				patch(f"{MODULE}.frappe.get_doc", return_value=payment_entry) as get_doc,
				patch.object(payment_entry, "check_permission") as check_permission,
				patch(f"{MODULE}.PaymentRefund") as payment_refund,
			):
				# Assert the ordering, not just that permission was eventually checked.
				payment_refund.side_effect = lambda doc: (
					check_permission.assert_called_once_with("write") or refund
				)
				refund_payment(frappe.as_json(payload))

				get_doc.assert_called_once_with("Payment Entry", payment_entry.name)
				payment_refund.assert_called_once_with(payment_entry.as_dict())
				refund.refund.assert_called_once_with()

	def test_missing_payment_does_not_initialize_a_refund(self):
		with (
			patch(f"{MODULE}.frappe.get_doc", side_effect=frappe.DoesNotExistError),
			patch(f"{MODULE}.PaymentRefund") as payment_refund,
		):
			with self.assertRaises(frappe.DoesNotExistError):
				refund_payment(frappe.as_json({"name": "ACC-PAY-MISSING"}))

		payment_refund.assert_not_called()

	def _payment_entry(self):
		payment_entry = frappe.new_doc("Payment Entry")
		payment_entry.update(
			{
				"name": "ACC-PAY-TEST-0001",
				"payment_type": "Receive",
				"payment_request": "PR-TEST-0001",
				"reference_no": "paym_stored",
				"paid_amount": 100,
				"total_allocated_amount": 100,
				"references": [{"reference_doctype": "Sales Invoice", "reference_name": "SINV-STORED"}],
			}
		)
		return payment_entry


class TestPaymentRefund(FrappeTestCase):
	"""The refund button books a void (an uncaptured authorisation cancelled by the gateway) as a
	cancelled receipt, and a real refund as a credit note plus a refund entry."""

	def test_void_cancels_the_receipt_and_books_no_refund_entry(self):
		refund = self._refund(is_void=True)

		booked = self._run(refund)

		booked.original_payment.cancel.assert_called_once()
		booked.get_payment_entry.assert_not_called()
		refund.return_doc.submit.assert_called_once()
		self.assertEqual(refund.return_doc.update_outstanding_for_self, 0)

	def test_refund_of_a_captured_payment_books_a_refund_entry(self):
		refund = self._refund(is_void=False)

		booked = self._run(refund)

		booked.original_payment.cancel.assert_not_called()
		booked.get_payment_entry.assert_called_once()
		booked.refund_entry.submit.assert_called_once()
		self.assertEqual(refund.return_doc.update_outstanding_for_self, 1)

	def test_void_falls_back_to_a_refund_entry_when_the_receipt_cannot_be_cancelled(self):
		refund = self._refund(is_void=True)

		booked = self._run(refund, cancel_error=frappe.ValidationError("closed period"))

		booked.get_payment_entry.assert_called_once()
		booked.refund_entry.submit.assert_called_once()
		self.assertEqual(refund.return_doc.update_outstanding_for_self, 1)

	def test_partial_refund_is_never_a_void(self):
		refund = self._refund(is_void=True, allocated=40.0)

		booked = self._run(refund)

		refund.controller._refund_is_void.assert_not_called()
		booked.original_payment.cancel.assert_not_called()
		booked.get_payment_entry.assert_called_once()

	def test_stancer_void_is_read_from_the_payment_status(self):
		refund = self._refund(is_void=True)
		refund.is_v2 = False
		refund.stancer_settings = MagicMock()
		refund.stancer_settings.create_refund.return_value = {"id": "refd_1"}
		refund.stancer_settings.payment_was_voided.return_value = True

		booked = self._run(refund)

		refund.stancer_settings.payment_was_voided.assert_called_once_with("paym_1")
		booked.original_payment.cancel.assert_called_once()
		booked.get_payment_entry.assert_not_called()

	def test_lyra_tells_a_void_from_a_refund(self):
		void = {"operationType": "DEBIT", "detailedStatus": "CANCELLED"}
		credit = {"operationType": "CREDIT", "detailedStatus": "AUTHORISED"}

		self.assertTrue(LyraController._refund_is_void(None, void))
		self.assertFalse(LyraController._refund_is_void(None, credit))
		self.assertFalse(LyraController._refund_is_void(None, {}))

	# ---- helpers ---------------------------------------------------------
	def _refund(self, is_void: bool, allocated: float = 100.0) -> PaymentRefund:
		"""A PaymentRefund on a v2 gateway, built without touching the database."""
		refund = PaymentRefund.__new__(PaymentRefund)
		refund.doc = frappe._dict(
			name="ACC-PAY-TEST-0001",
			payment_type="Receive",
			payment_request="PR-TEST-0001",
			reference_no="paym_1",
			paid_amount=100.0,
			total_allocated_amount=allocated,
			deductions=[],
			references=[{"reference_doctype": "Sales Invoice", "reference_name": "SINV-TEST-0001"}],
		)
		refund.gateway = "_Test Gateway"
		refund.is_v2 = True
		refund.controller = MagicMock()
		refund.controller._refund.return_value = {"uuid": "txn-1"}
		refund.controller._refund_is_void.return_value = is_void
		refund.psl = MagicMock(amount=100.0)
		refund.stancer_settings = None
		refund.reference = frappe._dict()
		refund.return_doc = frappe._dict()
		refund.refund_doc = {}
		refund.refund_reference = None
		return refund

	def _run(self, refund: PaymentRefund, cancel_error: Exception | None = None) -> frappe._dict:
		booked = frappe._dict(
			original_payment=MagicMock(),
			refund_entry=MagicMock(paid_amount=100.0, received_amount=100.0),
			get_payment_entry=MagicMock(),
		)
		booked.get_payment_entry.return_value = booked.refund_entry
		if cancel_error:
			booked.original_payment.cancel.side_effect = cancel_error
		return_doc = MagicMock(doctype="Sales Invoice", name="SINV-RET-0001")
		real_get_doc = frappe.get_doc

		def get_doc(doctype, *args, **kwargs):
			# Only the receipt is mocked: frappe itself loads other documents (System Settings for
			# nowdate()) and caches them, and a mock cannot be pickled into the cache.
			if doctype == "Payment Entry":
				return booked.original_payment
			return real_get_doc(doctype, *args, **kwargs)

		with (
			patch.object(PaymentRefund, "validate_refund_prerequisites"),
			patch(
				"erpnext.controllers.sales_and_purchase_return.make_return_doc",
				return_value=return_doc,
			),
			patch(
				"erpnext.accounts.doctype.payment_entry.payment_entry.get_payment_entry",
				booked.get_payment_entry,
			),
			patch(f"{MODULE}.frappe.get_doc", side_effect=get_doc),
			patch(f"{MODULE}.frappe.db.savepoint"),
			patch(f"{MODULE}.frappe.db.rollback") as rollback,
			patch(f"{MODULE}.frappe.log_error", side_effect=_record_traceback) as log_error,
		):
			refund.refund()

		if not cancel_error:
			# refund() swallows errors into the log; a silent failure must not pass as success.
			self.assertFalse(log_error.called, "\n".join(_record_traceback.seen))
			rollback.assert_not_called()
		else:
			# Only the cancellation is undone, not the whole refund.
			rollback.assert_called_once_with(save_point="void_payment")
		return_doc.insert.assert_called_once()
		return booked


def _record_traceback(*args, **kwargs):
	"""Keep the traceback refund() swallows, so a failing assertion shows the real error."""
	_record_traceback.seen.append(traceback.format_exc())


_record_traceback.seen = []

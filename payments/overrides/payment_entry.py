import frappe
from frappe import _
from frappe.utils import flt, nowdate

from payments.controllers.payment_controller import PaymentController, get_v2_controller_class
from payments.payment_gateways.doctype.stancer_settings.stancer_settings import PAYMENT_STATUSES
from payments.types import SessionStates
from payments.utils import is_v2_gateway

# ERPNext (get_payment_entry / make_return_doc) is imported lazily inside the methods that use it so
# this module imports cleanly on a Frappe-only site where ERPNext is not installed.


@frappe.whitelist()
def can_be_refunded(doc: str):
	doc = frappe._dict(frappe.parse_json(doc))
	return bool(is_available_for_refund(doc))


def is_available_for_refund(doc) -> bool:
	if doc.payment_type != "Receive":
		return False

	# The refund books a single return document, so a payment spread over several references can't be
	# refunded through this button.
	if len(doc.references) > 1:
		return False

	gateway = _gateway_for_payment(doc)
	if not gateway:
		return False

	if is_v2_gateway(gateway):
		return _v2_refund_available(doc, gateway)

	return _stancer_refund_available(doc, gateway)


def _gateway_for_payment(doc) -> str | None:
	if not doc.get("payment_request"):
		return None
	return frappe.db.get_value("Payment Request", doc["payment_request"], "payment_gateway")


def _stancer_refund_available(doc, gateway) -> bool:
	"""v1 Stancer: refundable once the Stancer payment reached a success status."""
	if frappe.db.get_value("Payment Gateway", gateway, "gateway_settings") != "Stancer Settings":
		return False
	if not doc.reference_no or not doc.reference_no.startswith("paym_"):
		return False
	controller_name = frappe.db.get_value("Payment Gateway", gateway, "gateway_controller")
	settings = frappe.get_doc("Stancer Settings", controller_name)
	payment = settings.get_payments_api().get_one(doc.reference_no)
	return payment.get("status") in PAYMENT_STATUSES["success"]


def _v2_refund_available(doc, gateway) -> bool:
	"""v2 gateways: refundable when the controller implements ``_refund`` and its session settled."""
	if not _controller_supports_refund(gateway):
		return False
	psl = _resolve_psl(doc)
	# gateway_charge_id is the id a refund acts on; without it there is nothing to refund.
	return bool(psl and psl.gateway_charge_id) and psl.status in (
		SessionStates.PAID.value,
		SessionStates.PARTIALLY_REFUNDED.value,
	)


def _controller_supports_refund(gateway) -> bool:
	gateway_settings = frappe.db.get_value("Payment Gateway", gateway, "gateway_settings")
	controller_cls = get_v2_controller_class(gateway_settings)
	# Not every v2 gateway can refund — only those that override the base ``_refund`` adapter.
	return controller_cls is not None and controller_cls._refund is not PaymentController._refund


def _resolve_psl(doc):
	psl_name = frappe.db.get_value("Payment Request", doc.get("payment_request"), "payment_session_log")
	return frappe.get_doc("Payment Session Log", psl_name) if psl_name else None


@frappe.whitelist(methods=["POST"])
def refund_payment(doc: str):
	# Only trust the name from the request: amounts, references and gateway links come from storage.
	payment_entry = frappe.get_doc("Payment Entry", frappe.parse_json(doc)["name"])
	payment_entry.check_permission("write")
	PaymentRefund(payment_entry.as_dict()).refund()


class PaymentRefund:
	def __init__(self, doc):
		self.doc = doc
		self.payment_request = self.doc.get("payment_request")
		self.gateway = frappe.db.get_value("Payment Request", doc["payment_request"], "payment_gateway")
		if not self.gateway:
			frappe.throw(
				_("A refund can only be triggered if a payment gateway is linked to the payment request.")
			)
		self.is_v2 = is_v2_gateway(self.gateway)
		self.controller = None
		self.psl = None
		self.stancer_settings = None
		if self.is_v2:
			self.controller = PaymentController.for_gateway(self.gateway)
			self.psl = _resolve_psl(self.doc)
			self.controller.psl = self.psl
		else:
			gateway_name = frappe.db.get_value("Payment Gateway", self.gateway, "gateway_controller")
			self.stancer_settings = frappe.get_cached_doc("Stancer Settings", gateway_name)
		self.reference = frappe._dict()
		self.return_doc = frappe._dict()
		self.refund_doc = {}
		self.refund_reference = None

	def refund(self):
		"""Validate everything that can be validated, ask the gateway to refund, then book the refund.

		A failure before the gateway call moves no money: it is raised as is, so the user sees why the
		refund was refused. A failure after it cannot be undone at the gateway: it is recorded and
		raised with that fact, instead of being swallowed while the desk reports a success.
		"""
		if self.doc.references:
			self.validate_refund_prerequisites()
			self.create_return_for_reference()
			self.validate_refund_amount()

		self.generate_refund()
		try:
			self.book_refund()
		except Exception as exception:
			frappe.db.rollback()
			self._report_unbooked_refund(exception)

		if self.is_v2:
			self._settle_v2_session()

	def validate_refund_prerequisites(self):
		if not is_available_for_refund(self.doc):
			frappe.throw(_("This document is not available for refund."))

	def validate_refund_amount(self):
		"""Refuse a refund the credit note cannot carry, before the gateway moves any money.

		The credit note only returns what is not credited yet. When a credit note already covers part
		of the invoice, it is smaller than the payment, and the refund entry for the full payment would
		be refused once the gateway had already refunded it.
		"""
		returnable = max(
			abs(flt(self.return_doc.get("grand_total"))), abs(flt(self.return_doc.get("rounded_total")))
		)
		refund_amount = flt(self.doc.total_allocated_amount)
		if refund_amount - returnable > 0.005:
			frappe.throw(
				_(
					"This payment allocated {0} to {1}, but only {2} can still be credited on it: a credit "
					"note already covers part of it. Refund this payment from the payment gateway, then "
					"book the refund by hand."
				).format(
					frappe.bold(refund_amount),
					frappe.bold(self.reference.reference_name),
					frappe.bold(returnable),
				),
				title=_("Refund not possible"),
			)

	def _report_unbooked_refund(self, exception: Exception):
		"""The gateway refunded the money but its booking failed: keep a durable trace, then tell the user.

		On a v2 gateway, the session is moved to (Partially) Refunded and a Payment Reconciliation Issue
		is opened, so that the refund button is no longer offered for money already given back.
		"""
		details = _(
			"The payment gateway refunded {0} for {1}, but the refund could not be booked. "
			"Book it by hand."
		).format(self.doc.total_allocated_amount, self.doc.name)
		error_log = frappe.log_error(_("Payment Refund Error"))
		if self.is_v2 and self.psl:
			from payments.payments.doctype.payment_reconciliation_issue.payment_reconciliation_issue import (
				PaymentReconciliationIssue,
			)

			self.psl.reload()
			self._settle_v2_session()
			PaymentReconciliationIssue.open_for_session(
				self.psl,
				f"{details}\n\n{exception}",
				issue_type="Refund Booking Failure",
				error_log=getattr(error_log, "name", None),
			)
		# Durable on its own: the error raised below rolls back the rest of the request.
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
		frappe.throw(f"{details}<br><br>{exception}", title=_("Refund not booked"))

	def create_return_for_reference(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		self.reference = frappe._dict(
			self.doc.references[0]
		)  # For now we only allow refund against a single reference
		self.return_doc = make_return_doc(self.reference.reference_doctype, self.reference.reference_name)
		self.return_doc.advances = []
		self.return_doc.flags.no_reconciliation_message_for_returns = True
		# Inserted now so it is validated before the gateway moves money; submitted in book_refund, once
		# we know whether the gateway refunded or voided.
		self.return_doc.insert()

	def book_refund(self):
		if self.is_void() and self.cancel_original_payment():
			self.submit_return(against_invoice=True)
			return
		self.submit_return()
		self.generate_payments()

	def is_void(self) -> bool:
		"""Did the gateway cancel an authorisation it never captured, rather than refund money?

		Only a full refund can be a void: cancelling the whole receipt for a partial one would be wrong.
		"""
		if flt(self.doc.total_allocated_amount) < flt(self.doc.paid_amount):
			return False
		if self.is_v2:
			return self.controller._refund_is_void(self.refund_doc)
		return self.stancer_settings.payment_was_voided(self.doc.reference_no)

	def cancel_original_payment(self) -> bool:
		"""Cancel the receipt of money that never came in. When it cannot be cancelled (a closed period,
		for instance), fall back to the refund entry: the books still balance."""
		frappe.db.savepoint("void_payment")
		try:
			frappe.get_doc("Payment Entry", self.doc.name).cancel()
		except frappe.ValidationError:
			frappe.db.rollback(save_point="void_payment")
			frappe.log_error(_("Payment void: could not cancel {0}").format(self.doc.name))
			return False
		return True

	def submit_return(self, against_invoice: bool = False):
		if not self.doc.references:
			return
		# On a void the receipt is cancelled, so the credit note settles the original invoice directly.
		self.return_doc.update_outstanding_for_self = 0 if against_invoice else 1
		self.return_doc.submit()

	def generate_refund(self):
		if self.is_v2:
			self._generate_v2_refund()
		else:
			self._generate_stancer_refund()

	def _generate_stancer_refund(self):
		self.refund_doc = self.stancer_settings.create_refund(
			payment_id=self.doc.reference_no, amount=self.doc.total_allocated_amount
		)
		if self.refund_doc.get("error"):
			frappe.throw(title=_("Stancer refund error"), msg=self.refund_doc.get("error"))
		self.refund_reference = self.refund_doc.get("id")

	def _generate_v2_refund(self):
		if not self.psl:
			frappe.throw(_("No payment session is linked to this payment; it cannot be refunded."))
		self.controller.psl = self.psl
		self.refund_doc = self.controller._refund(self.psl, amount=self.doc.total_allocated_amount) or {}
		# The gateway's refund transaction id, recorded on the reverse Payment Entry for audit.
		self.refund_reference = self.refund_doc.get("uuid") or self.refund_doc.get("id")

	def _settle_v2_session(self):
		"""Move the session to (Partially) Refunded now, rather than waiting on the gateway's refund
		notification: a Paid session is terminal, so the scheduled reconciler never re-polls it, and a
		later notification only re-asserts the state we set here."""
		if not self.psl:
			return
		fully_refunded = flt(self.doc.total_allocated_amount) >= flt(self.psl.amount)
		state = SessionStates.REFUNDED if fully_refunded else SessionStates.PARTIALLY_REFUNDED
		# "user" — the refund was triggered from the desk; the message records that it was a refund.
		self.psl.transition(state, source="user", message=_("Refund issued through {0}").format(self.gateway))

	def generate_payments(self):
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

		if self.doc.references:
			payment_entry = get_payment_entry(
				dt=self.return_doc.doctype,
				dn=self.return_doc.name,
				party_amount=self.doc.total_allocated_amount * -1,
			)
			payment_entry.payment_type = "Pay"

			fees = 0.0
			for deduction in self.doc.deductions:
				payment_entry.append(
					"deductions",
					{
						"account": deduction["account"],
						"cost_center": deduction["cost_center"],
						"amount": deduction["amount"] * -1,
					},
				)
				fees += flt(deduction["amount"])

			if fees:
				payment_entry.update(
					{
						"paid_amount": flt(payment_entry.paid_amount) - fees,
						"received_amount": flt(payment_entry.received_amount) - fees,
					}
				)
			payment_entry.payment_request = self.doc.payment_request
			payment_entry.reference_no = self.refund_reference
			payment_entry.reference_date = nowdate()
			payment_entry.insert()
			payment_entry.submit()
		else:
			payment_entry = frappe.copy_doc(self.doc)
			payment_entry.payment_type = "Pay"
			payment_entry.paid_amount = payment_entry.paid_amount * -1
			for deduction in payment_entry.deductions:
				deduction["amount"] = deduction["amount"] * 1
			payment_entry.insert()
			payment_entry.submit()

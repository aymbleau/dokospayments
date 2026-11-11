# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

import uuid

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import now_datetime

from payments.types import LATE_PAYABLE_STATES, STATE_RANK, TERMINAL_STATES, SessionStates


def _state_value(state) -> str:
	"""Accept either a SessionStates enum or a plain string and return the string value."""
	return state.value if isinstance(state, SessionStates) else str(state)


class PaymentSessionLog(Document):
	# The single source of truth for allowed state transitions. A transition is applied only if the
	# target state is listed for the current state here (which, by construction, only ever moves
	# forward). Re-asserting the current state is an idempotent no-op that still records a log line.
	# This is what makes out-of-order and duplicate webhook delivery safe.
	TRANSITIONS: dict[str, set[str]] = {  # noqa: RUF012
		SessionStates.CREATED.value: {
			SessionStates.INITIATED.value,
			SessionStates.STARTED.value,
			SessionStates.QUEUED.value,
			SessionStates.PROCESSING.value,
			SessionStates.PAID.value,
			SessionStates.FAILED.value,
			SessionStates.ERROR.value,
			SessionStates.ABANDONED.value,
		},
		SessionStates.INITIATED.value: {
			SessionStates.STARTED.value,
			SessionStates.QUEUED.value,
			SessionStates.PROCESSING.value,
			SessionStates.PAID.value,
			SessionStates.FAILED.value,
			SessionStates.ERROR.value,
			SessionStates.ABANDONED.value,
		},
		SessionStates.STARTED.value: {
			SessionStates.QUEUED.value,
			SessionStates.PROCESSING.value,
			SessionStates.PAID.value,
			SessionStates.FAILED.value,
			SessionStates.ERROR.value,
			SessionStates.ABANDONED.value,
		},
		SessionStates.QUEUED.value: {
			SessionStates.PROCESSING.value,
			SessionStates.PAID.value,
			SessionStates.FAILED.value,
			SessionStates.ERROR.value,
			SessionStates.ABANDONED.value,
		},
		SessionStates.PROCESSING.value: {
			SessionStates.PAID.value,
			SessionStates.FAILED.value,
			SessionStates.ERROR.value,
			SessionStates.ABANDONED.value,
		},
		SessionStates.PAID.value: {
			SessionStates.REFUNDED.value,
			SessionStates.PARTIALLY_REFUNDED.value,
		},
		SessionStates.PARTIALLY_REFUNDED.value: {
			SessionStates.REFUNDED.value,
			SessionStates.PARTIALLY_REFUNDED.value,
		},
		# A payment the gateway confirms after we closed the attempt is still a payment: see
		# LATE_PAYABLE_STATES.
		SessionStates.FAILED.value: {SessionStates.PAID.value},
		SessionStates.ERROR.value: {SessionStates.PAID.value},
		SessionStates.ABANDONED.value: {SessionStates.PAID.value},
		SessionStates.REFUNDED.value: set(),
	}

	def before_insert(self):
		if not self.correlation_id:
			self.correlation_id = uuid.uuid4().hex
		if not self.status:
			self.status = SessionStates.CREATED.value

		# Historical rows imported by the Payment Session migration are inserted as-is (they may
		# legitimately include several attempts per reference, including already-paid ones).
		if self.flags.get("skip_attempt_guards"):
			return

		self._block_if_already_paid()
		self._close_prior_open_attempts()

	def _block_if_already_paid(self):
		"""Refuse to start a new attempt for a reference that already has a successful one."""
		if not (self.reference_doctype and self.reference_docname):
			return
		if frappe.db.exists(
			"Payment Session Log",
			{
				"status": SessionStates.PAID.value,
				"reference_doctype": self.reference_doctype,
				"reference_docname": self.reference_docname,
			},
		):
			frappe.throw(_("This payment has already been completed successfully."))

	def _close_prior_open_attempts(self):
		"""Abandon any still-open attempt for the same reference so only one attempt is ever live.

		This is what makes the multi-method flow safe: picking Card, abandoning, then picking SEPA
		produces two logs, but only the latest is active.
		"""
		if not (self.reference_doctype and self.reference_docname):
			return
		for prior in frappe.get_all(
			"Payment Session Log",
			filters={
				"terminal": 0,
				"reference_doctype": self.reference_doctype,
				"reference_docname": self.reference_docname,
			},
			pluck="name",
		):
			doc = frappe.get_doc("Payment Session Log", prior)
			doc.transition(
				SessionStates.ABANDONED, source="system", message=_("Superseded by a new payment attempt")
			)

	# ------------------------------------------------------------------
	# State machine — transition() is the ONLY place status is mutated.
	# ------------------------------------------------------------------
	def transition(self, to_state, source="system", event_id=None, message=None) -> bool:
		"""Move the log to ``to_state`` if allowed. Returns True if the state actually changed.

		Monotonic and idempotent: re-asserting the current state records a log line but does not
		change anything, and a transition that is not in ``TRANSITIONS`` for the current state is
		rejected (recorded, ignored). Takes a row lock so concurrent webhook/redirect/poll callers
		serialise on the authoritative status.
		"""
		to_state = _state_value(to_state)

		# Lock the row and read the authoritative current status (guards against races between a
		# redirect and a webhook arriving at the same time). The lock is held until this transaction
		# commits, so the save() below is atomic with respect to other callers.
		current = frappe.db.get_value("Payment Session Log", self.name, "status", for_update=True)
		if current is None:
			current = self.status
		# Sync self to the authoritative value so we never persist a stale in-memory status.
		self.status = current

		if to_state == current:
			self._record(current, to_state, source, event_id, message or _("Re-asserted"))
			return False

		if to_state not in self.TRANSITIONS.get(current, set()):
			self._record(
				current,
				to_state,
				source,
				event_id,
				message or _("Rejected transition {0} → {1}").format(current, to_state),
			)
			return False

		if current in LATE_PAYABLE_STATES and not message:
			message = _("Paid after the attempt was closed as {0}").format(_(current))

		self.status = to_state
		if to_state in TERMINAL_STATES:
			self.terminal = 1
			self.next_poll_at = None
		self._record(current, to_state, source, event_id, message)
		return True

	def _record(self, from_status, to_status, source, event_id, message):
		self.append(
			"loglines",
			{
				"timestamp": now_datetime(),
				"from_status": from_status,
				"to_status": to_status,
				"source": source,
				"event_id": event_id,
				"message": message,
			},
		)
		self.save(ignore_permissions=True)

	# ------------------------------------------------------------------
	# Reconciler helpers
	# ------------------------------------------------------------------
	def schedule_poll(self, when):
		self.db_set("next_poll_at", when, update_modified=False)

	def is_terminal(self) -> bool:
		return _state_value(self.status) in TERMINAL_STATES

	@staticmethod
	def state_rank(state) -> int:
		return STATE_RANK.get(_state_value(state), -1)

	# ------------------------------------------------------------------
	# Log clearing
	# ------------------------------------------------------------------
	@staticmethod
	def clear_old_logs(days: int = 180) -> None:
		"""Purge old sessions — but never by age alone.

		A Payment Session Log is the authoritative record of an attempt, not chatter, so clearing it
		can destroy exactly the evidence the design exists to preserve. Three classes of row are kept
		regardless of age:

		- **non-terminal** — an attempt whose outcome is still unknown is the one thing objective 2
		  says must never be lost;
		- **escalated** — it has an open Payment Reconciliation Issue against it;
		- **money-bearing terminals** (``Paid`` and the refund states) — a chargeback or dispute can
		  land 120+ days after payment, and the refund path needs the session it refunds.

		What that leaves is the genuinely disposable tail: abandoned, failed and errored attempts that
		reached a terminal state and carry no Payment Entry.
		"""
		from frappe.query_builder import Interval
		from frappe.query_builder.functions import Now

		table = frappe.qb.DocType("Payment Session Log")
		disposable = (
			SessionStates.ABANDONED.value,
			SessionStates.FAILED.value,
			SessionStates.ERROR.value,
		)
		frappe.db.delete(
			table,
			filters=(
				(table.modified < (Now() - Interval(days=days)))
				& (table.terminal == 1)
				& (table.escalated == 0)
				& (table.payment_entry.isnull())
				& (table.status.isin(disposable))
			),
		)

# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

"""Reconciliation — the mechanism that guarantees no started payment stays in an unknown state.

Every non-terminal Payment Session Log carries a ``next_poll_at``. ``poll_pending_sessions`` (run on a
short cron) re-queries the gateway for each due session with exponential backoff; once a per-flow-type
deadline passes, the session is escalated to ``Error`` and a visible ``Payment Reconciliation Issue``
is raised rather than left as a silent log line. ``sweep_stale_sessions`` abandons sessions that never
left the earliest states. No v2 gateway exists yet, so in practice these no-op until Phase 2.
"""

import frappe
from frappe.utils import add_to_date, cint, get_datetime, now_datetime

from payments.controllers import PaymentController
from payments.types import SessionStates

# Backoff (minutes) between successive polls of a non-terminal session.
BACKOFF_MINUTES = [2, 5, 15, 30, 60, 120, 360, 720]

# Per-flow-type deadline (hours) after which a still-non-terminal session is escalated. Bank debits
# (Mandated Charge) legitimately take days, so their deadline is far longer than a redirect checkout.
ESCALATION_HOURS = {
	"Checkout": 72,
	"Mandate Setup": 72,
	"Mandated Charge": 336,
	"Refund": 72,
}
DEFAULT_ESCALATION_HOURS = 72

_SAVEPOINT = "reconcile_session"


def poll_pending_sessions():
	now = now_datetime()
	for name in frappe.get_all(
		"Payment Session Log",
		filters={"terminal": 0, "next_poll_at": ["<=", now]},
		pluck="name",
	):
		# One unsalvageable session must not take the batch down with it. Only the gateway round-trip
		# inside _reconcile_one is guarded; a row whose reload or escalation raises would otherwise
		# abort the whole tick, and since rows come back newest-first, every older session behind it
		# would go unreconciled for as long as the bad row kept failing.
		#
		# The savepoint is what makes swallowing safe: an escalation that dies partway through would
		# otherwise leave its half-written session (terminal Error, escalated, no Issue raised) to be
		# committed with the rest of the batch.
		frappe.db.savepoint(_SAVEPOINT)
		try:
			_reconcile_one(name)
		except Exception:
			frappe.db.rollback(save_point=_SAVEPOINT)
			# Nothing advanced this row's schedule (that is the last thing _reconcile_one does), so
			# without backing it off here a deterministic failure is re-selected on every tick forever
			# and never gets near its deadline to be escalated into a visible issue.
			_schedule_next(name)
			frappe.log_error(
				"Payment reconciliation error",
				reference_doctype="Payment Session Log",
				reference_name=name,
			)


def _reconcile_one(name):
	psl = frappe.get_doc("Payment Session Log", name)
	try:
		controller = PaymentController.for_gateway(psl.payment_gateway)
		controller.psl = psl
		controller.reconcile(psl)
	except Exception:
		frappe.log_error(
			"Payment reconciliation error",
			reference_doctype="Payment Session Log",
			reference_name=name,
		)

	psl.reload()
	if psl.terminal:
		return

	if _past_deadline(psl):
		_escalate(psl)
	else:
		_schedule_next(psl.name)


def _schedule_next(name):
	"""Push a session's next poll out by its backoff step.

	Takes a name rather than a document because the failure path calls this after rolling back to the
	savepoint, where any document read inside the failed attempt is no longer trustworthy.
	"""
	attempts = cint(frappe.db.get_value("Payment Session Log", name, "poll_attempts"))
	minutes = BACKOFF_MINUTES[min(attempts, len(BACKOFF_MINUTES) - 1)]
	frappe.db.set_value(
		"Payment Session Log",
		name,
		{"poll_attempts": attempts + 1, "next_poll_at": add_to_date(now_datetime(), minutes=minutes)},
		update_modified=False,
	)


def _past_deadline(psl) -> bool:
	hours = ESCALATION_HOURS.get(psl.flow_type, DEFAULT_ESCALATION_HOURS)
	return now_datetime() > add_to_date(get_datetime(psl.creation), hours=hours)


def _escalate(psl):
	psl.transition(
		SessionStates.ERROR,
		source="poller",
		message="Escalated: no terminal state reached before the deadline",
	)
	psl.db_set("escalated", 1)
	if not frappe.db.exists(
		"Payment Reconciliation Issue", {"payment_session_log": psl.name, "status": "Open"}
	):
		frappe.get_doc(
			{
				"doctype": "Payment Reconciliation Issue",
				"issue_type": "Stuck Session",
				"status": "Open",
				"payment_gateway": psl.payment_gateway,
				"payment_session_log": psl.name,
				"reference_doctype": psl.reference_doctype,
				"reference_docname": psl.reference_docname,
				"amount": psl.amount,
				"currency": psl.currency,
				"details": "Payment session did not reach a terminal state before its deadline.",
			}
		).insert(ignore_permissions=True)


def sweep_stale_sessions():
	"""Abandon sessions stuck in the earliest states long enough that no gateway activity is expected."""
	cutoff = add_to_date(now_datetime(), minutes=-30)
	early_states = [
		SessionStates.CREATED.value,
		SessionStates.INITIATED.value,
		SessionStates.STARTED.value,
	]
	for name in frappe.get_all(
		"Payment Session Log",
		filters={"terminal": 0, "status": ["in", early_states], "modified": ["<", cutoff]},
		pluck="name",
	):
		try:
			psl = frappe.get_doc("Payment Session Log", name)
			psl.transition(SessionStates.ABANDONED, source="poller", message="Abandoned: no gateway activity")
		except Exception:
			frappe.log_error(
				"Payment stale-sweep error",
				reference_doctype="Payment Session Log",
				reference_name=name,
			)

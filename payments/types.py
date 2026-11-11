# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

"""Gateway-agnostic value types for the v2 payment controller layer.

These are plain dataclasses / enums with no ``frappe.Document`` coupling so they can be passed
between ERPNext (the reference-document side) and the payments app (the gateway side) without either
importing the other's internals.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class SessionStates(str, Enum):
	"""The states a payment attempt (Payment Session Log) can be in.

	Ordering is defined by ``STATE_RANK`` below, not by declaration order. Terminal states are listed
	in ``TERMINAL_STATES``. ``Paid`` is terminal-but-observable: a refund/chargeback can still move a
	paid attempt to ``Refunded`` / ``Partially Refunded`` later.
	"""

	CREATED = "Created"
	INITIATED = "Initiated"
	STARTED = "Started"
	QUEUED = "Queued"
	PROCESSING = "Processing"
	PAID = "Paid"
	FAILED = "Failed"
	ERROR = "Error"
	ABANDONED = "Abandoned"
	REFUNDED = "Refunded"
	PARTIALLY_REFUNDED = "Partially Refunded"


# Monotonic rank: a transition is allowed only if it moves to a higher (or, for idempotent
# re-assertion, equal) rank AND is present in the allowed-transitions table on the doctype.
STATE_RANK: dict[str, int] = {
	SessionStates.CREATED.value: 0,
	SessionStates.INITIATED.value: 10,
	SessionStates.STARTED.value: 20,
	SessionStates.QUEUED.value: 30,
	SessionStates.PROCESSING.value: 40,
	SessionStates.FAILED.value: 50,
	SessionStates.ERROR.value: 50,
	SessionStates.ABANDONED.value: 50,
	SessionStates.PAID.value: 60,
	SessionStates.PARTIALLY_REFUNDED.value: 65,
	SessionStates.REFUNDED.value: 70,
}

# States from which no further progress is expected. ``Paid`` is terminal for the payment but stays
# observable for later refunds/disputes, so it is NOT auto-cleared by age.
TERMINAL_STATES: frozenset[str] = frozenset(
	{
		SessionStates.PAID.value,
		SessionStates.FAILED.value,
		SessionStates.ERROR.value,
		SessionStates.ABANDONED.value,
		SessionStates.REFUNDED.value,
	}
)

# Terminal states a gateway can still overturn with a payment. They are our own conclusions ("the
# payer left", "the card was declined", "no answer in time"), not the gateway's: a payer can pay a
# Checkout page after a decline, or pay from the e-mailed link after the session was swept. The
# money is the gateway's truth, so a later ``Paid`` must be accepted and booked from these states.
LATE_PAYABLE_STATES: frozenset[str] = frozenset(
	{
		SessionStates.FAILED.value,
		SessionStates.ERROR.value,
		SessionStates.ABANDONED.value,
	}
)


class FlowType(str, Enum):
	CHECKOUT = "Checkout"
	MANDATE_SETUP = "Mandate Setup"
	MANDATED_CHARGE = "Mandated Charge"
	REFUND = "Refund"


# PSLState is an alias kept for parity with upstream Frappe "Payments 2.0" naming.
PSLState = SessionStates


@dataclass
class TxData:
	"""Standardised transaction data handed to a gateway to initiate a payment.

	Field names/order mirror ``PaymentRequest.get_tx_data()`` in ERPNext. ``reference_doctype`` /
	``reference_docname`` point at the *Payment Request* (the wrapper that owns callbacks and
	reconciliation), not the underlying business document.
	"""

	amount: float
	currency: str
	reference_doctype: str
	reference_docname: str
	payer_contact: dict = field(default_factory=dict)
	payer_address: dict = field(default_factory=dict)
	loyalty_points: float | None = None
	discount_amount: float | None = None


@dataclass
class RemoteServerInitiationPayload:
	"""Decoded, gateway-agnostic result of a gateway's create/initiate call."""

	gateway_reference: str | None = None
	redirect_url: str | None = None
	client_secret: str | None = None
	raw: dict = field(default_factory=dict)


@dataclass
class Initiated:
	"""Result of ``PaymentController.initiate`` — the live controller plus the new PSL name."""

	controller: object
	psl_name: str


@dataclass
class Processed:
	"""Result of processing one webhook/redirect/poll against a PSL."""

	psl_name: str
	new_state: SessionStates
	changed: bool


@dataclass
class Proceeded:
	"""What is surfaced to the reference document after a terminal state is reached."""

	redirect_to: str | None = None
	message: str | None = None
	psl_name: str | None = None

# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

"""The contract between a settled payment and its business document.

A *reference document* is whatever a payment is for — a Payment Request (ERPNext), a Venue
Registration Form (webshop), etc. In the v1 flow gateways reached into it through the duck-typed
``on_payment_authorized(status, reference_no)``. The v2 flow formalises that into an explicit
protocol, registered per app via the ``payment_reference_doctypes`` hook, so any app can participate
without the payments app importing its internals.

Registration (in each app's ``hooks.py``)::

    payment_reference_doctypes = {"Payment Request": "erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest"}

The payments app never imports these classes; it resolves the reference document at runtime with
``frappe.get_doc(reference_doctype, reference_docname)`` and calls the protocol methods below.
"""

from typing import Protocol, runtime_checkable

import frappe


@runtime_checkable
class PaymentReferenceDocument(Protocol):
	"""What a document a payment is *for* must implement to drive the v2 flow."""

	def get_tx_data(self):
		...

	def on_payment_paid(self, psl):
		"""Settle the payment (create the Payment Entry / Sales Invoice). Return the Payment Entry."""
		...

	def on_payment_failed(self, psl):
		...

	def on_payment_refunded(self, psl, amount):
		...

	def get_redirection(self, psl=None):
		...


def is_registered_reference(reference_doctype: str) -> bool:
	"""True if an installed app declared ``reference_doctype`` as a payment reference document."""
	if not reference_doctype:
		return False
	mapping = frappe.get_hooks("payment_reference_doctypes") or {}
	return reference_doctype in mapping

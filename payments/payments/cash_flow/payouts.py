# Copyright (c) 2026, Dokos SAS and contributors
# For license information, please see license.txt

"""Money the payment service providers still owe the company.

A card payment is cashed by Stripe, Stancer or SumUp long before it reaches the
bank: the gateway keeps it, nets its fees and pays out a lump sum a few days
later. Between the two, the amount sits on the gateway's clearing account. The
``Payout`` document is what the gateway announced — its date and its **net**
amount, fees already deducted — so it is the only honest forecast of that
inflow.

Not double counting it depends on two rules:

* here, a payout the bank has already delivered (status ``Reconciled``, or a
  ``bank_transaction`` already linked) is an actual and is dropped;
* on the erpnext side, ``UnreconciledPayments`` only forecasts payment entries
  booked on one of the **company's bank accounts**. The payment entries of the
  PSP land on its clearing account, so they are not counted as bank cash and
  the payout stays the single source for that money.

``payments`` never imports erpnext at module load (``tests/test_no_erpnext_import``):
the app runs on sites without erpnext. The provider class therefore inherits
from erpnext's ``CashFlowProvider`` only on first access, which happens when the
forecast engine resolves the ``cash_flow_forecast_providers`` hook — that is,
on a site that has erpnext.
"""

import frappe
from frappe.utils import flt, getdate

PAYOUT_CONFIDENCE = 0.9

#: statuses of a payout the bank has not delivered yet
PENDING_STATUSES = ("Draft", "Booked", "Discrepancy")

_payouts_provider = None


def get_provider_class():
	"""The ``Payouts`` provider class, built against erpnext's provider base."""
	global _payouts_provider

	if _payouts_provider is None:
		from erpnext.accounts.cash_flow_forecast.providers.base import CashFlowItem, CashFlowProvider

		class Payouts(CashFlowProvider):
			"""Announced PSP payouts, at their payout date and net of fees."""

			group = "PSP Payouts"

			def get_items(self):
				payouts = frappe.get_all(
					"Payout",
					filters=self._filters(),
					fields=[
						"name",
						"payout_date",
						"net_amount",
						"bank_account",
						"payment_gateway",
					],
				)

				items = []
				for payout in payouts:
					amount = flt(payout.net_amount)
					if amount <= 0:
						continue
					items.append(
						CashFlowItem(
							date=getdate(payout.payout_date),
							amount=amount,
							voucher_type="Payout",
							voucher_no=payout.name,
							account=payout.bank_account,
							category=self.default_category,
							source=self.group,
							confidence=PAYOUT_CONFIDENCE,
							meta={"payment_gateway": payout.payment_gateway},
						)
					)
				return items

			def _filters(self):
				filters = {
					"docstatus": ("<", 2),
					"company": self.context.company,
					"status": ("in", PENDING_STATUSES),
					"bank_transaction": ("is", "not set"),
					"payout_date": (
						"between",
						[
							self.context.today or self.context.period_start,
							self.context.period_end,
						],
					),
				}
				# the user filtered the forecast on one bank account: only the
				# payouts landing there are part of that account's cash
				if self.context.get("bank_accounts"):
					filters["bank_account"] = ("in", self.context.bank_accounts)
				return filters

		_payouts_provider = Payouts

	return _payouts_provider


def __getattr__(name):
	# PEP 562: ``Payouts`` is resolved (and erpnext imported) only when asked for
	if name == "Payouts":
		return get_provider_class()
	raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

# Copyright (c) 2026, Dokos SAS and contributors
# For license information, please see license.txt

"""Tests for the PSP payout forecast provider."""

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, add_months, getdate, nowdate

from payments.payments.cash_flow import get_providers
from payments.payments.cash_flow.payouts import Payouts

COMPANY = "_Test Company"
GATEWAY = "_Test CF Payout Gateway"


class TestPayoutsProvider(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not frappe.db.exists("Payment Gateway", GATEWAY):
			frappe.get_doc({"doctype": "Payment Gateway", "gateway": GATEWAY}).insert()

	def setUp(self):
		frappe.db.delete("Payout", {"payment_gateway": GATEWAY})
		self.payout_date = getdate(add_days(nowdate(), 4))

	def make_payout(self, net_amount=950.0, **overrides):
		payout = frappe.get_doc(
			{
				"doctype": "Payout",
				"payment_gateway": GATEWAY,
				"gateway_payout_id": frappe.generate_hash(length=10),
				"company": COMPANY,
				"payout_date": self.payout_date,
				"currency": frappe.get_cached_value("Company", COMPANY, "default_currency"),
				"items": [
					{
						"gross_amount": net_amount + 50,
						"fee_amount": 50,
						"net_amount": net_amount,
					}
				],
			}
		)
		payout.update(overrides)
		return payout.insert()

	def context(self, **overrides):
		context = frappe._dict(
			company=COMPANY,
			scenario=None,
			period_start=getdate(nowdate()),
			period_end=getdate(add_months(nowdate(), 4)),
			today=getdate(nowdate()),
			resolver=None,
			items_by_provider={},
		)
		context.update(overrides)
		return context

	# ------------------------------------------------------------------

	def test_the_provider_is_registered_on_the_forecast_hook(self):
		self.assertEqual(get_providers(), {"Inflow": ["payments.payments.cash_flow.payouts.Payouts"]})
		self.assertIn(
			"payments.payments.cash_flow.get_providers",
			frappe.get_hooks("cash_flow_forecast_providers"),
		)
		self.assertEqual(Payouts.group, "PSP Payouts")

	def test_an_announced_payout_is_forecast_net_of_fees(self):
		payout = self.make_payout()

		items = Payouts(self.context(), "Inflow").get_items()

		self.assertEqual(len(items), 1)
		item = items[0]
		self.assertEqual(item.voucher_no, payout.name)
		self.assertEqual(item.voucher_type, "Payout")
		# the gross was 1000: the gateway keeps its 50 of fees
		self.assertEqual(item.amount, 950.0)
		self.assertEqual(item.date, self.payout_date)
		self.assertEqual(item.source, "PSP Payouts")
		self.assertEqual(item.confidence, 0.9)

	def test_a_reconciled_payout_is_an_actual_not_a_forecast(self):
		payout = self.make_payout()
		frappe.db.set_value("Payout", payout.name, "status", "Reconciled", update_modified=False)

		self.assertEqual(Payouts(self.context(), "Inflow").get_items(), [])

	def test_a_payout_outside_the_horizon_is_ignored(self):
		self.make_payout()

		context = self.context(period_end=getdate(nowdate()))
		self.assertEqual(Payouts(context, "Inflow").get_items(), [])

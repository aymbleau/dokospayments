# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

from unittest.mock import MagicMock, patch

import frappe
from erpnext.accounts.doctype.account.test_account import create_account
from frappe.tests.utils import FrappeTestCase
from frappe.utils import flt

COMPANY = "_Test Company"
MODE = "_Test PSP Mode"


class TestPayout(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		# Payments owns clearing_account / fee_tax_rate as custom fields on Mode of Payment Account;
		# ensure they exist before we build a Mode of Payment Account below (independent of whether the
		# erpnext side has merged).
		from payments.utils.utils import make_custom_fields

		make_custom_fields()
		cls.clearing = create_account(
			account_name="PSP Clearing", parent_account="Current Assets - _TC", company=COMPANY
		)
		cls.fee = create_account(account_name="PSP Fees", parent_account="Expenses - _TC", company=COMPANY)
		cls.tax = create_account(
			account_name="PSP Fee VAT", parent_account="Current Assets - _TC", company=COMPANY
		)
		cls.bank_gl = create_account(
			account_name="PSP Bank",
			parent_account="Bank Accounts - _TC",
			company=COMPANY,
			account_type="Bank",
		)
		cls.cost_center = frappe.db.get_value("Cost Center", {"company": COMPANY, "is_group": 0}, "name")

		if not frappe.db.exists("Mode of Payment", MODE):
			frappe.get_doc(
				{
					"doctype": "Mode of Payment",
					"mode_of_payment": MODE,
					"accounts": [
						{
							"company": COMPANY,
							"default_account": cls.bank_gl,
							"clearing_account": cls.clearing,
							"fee_account": cls.fee,
							"tax_account": cls.tax,
							"fee_tax_rate": 20,
							"cost_center": cls.cost_center,
						}
					],
				}
			).insert(ignore_permissions=True)

		if not frappe.db.exists("Bank", "_Test PSP Bank"):
			frappe.get_doc({"doctype": "Bank", "bank_name": "_Test PSP Bank"}).insert(ignore_permissions=True)
		cls.gateway = frappe.db.get_value("Payment Gateway", {}, "name")
		# An item that matches no session falls back to the gateway's own Mode of Payment Account.
		frappe.db.set_value(
			"Mode of Payment Account",
			{"parent": MODE, "company": COMPANY},
			"payment_gateway",
			cls.gateway,
		)

		cls.bank_account = frappe.db.get_value("Bank Account", {"account": cls.bank_gl})
		if not cls.bank_account:
			cls.bank_account = (
				frappe.get_doc(
					{
						"doctype": "Bank Account",
						"account_name": "_Test PSP",
						"bank": "_Test PSP Bank",
						"account": cls.bank_gl,
						"company": COMPANY,
					}
				)
				.insert(ignore_permissions=True)
				.name
			)

	def _make_payout(self, gateway_payout_id, items):
		payout = frappe.new_doc("Payout")
		payout.payment_gateway = self.gateway
		payout.gateway_payout_id = gateway_payout_id
		payout.company = COMPANY
		payout.currency = "INR"
		payout.bank_account = self.bank_account
		for it in items:
			payout.append("items", {"mode_of_payment": MODE, **it})
		payout.insert(ignore_permissions=True)
		return payout

	def test_payout_books_balanced_journal_entry(self):
		# gross 100, fee 3 (VAT-incl), net 97; 20% fee VAT -> tax 0.5, fee ex-VAT 2.5
		payout = self._make_payout(
			"po_test_1",
			[{"gross_amount": 100, "fee_amount": 3, "net_amount": 97, "gateway_reference": "ch_1"}],
		)
		payout.submit()

		self.assertEqual(payout.status, "Booked")
		self.assertTrue(payout.journal_entry)

		je = frappe.get_doc("Journal Entry", payout.journal_entry)
		self.assertEqual(je.docstatus, 1)
		self.assertAlmostEqual(flt(je.total_debit), flt(je.total_credit))
		self.assertAlmostEqual(flt(je.total_debit), 100.0)

		by_account = {}
		for row in je.accounts:
			by_account.setdefault(row.account, {"debit": 0, "credit": 0})
			by_account[row.account]["debit"] += flt(row.debit_in_account_currency)
			by_account[row.account]["credit"] += flt(row.credit_in_account_currency)

		# Clearing credited by gross (offsets the gross the Payment Entry debited -> nets to zero).
		self.assertAlmostEqual(by_account[self.clearing]["credit"], 100.0)
		self.assertAlmostEqual(by_account[self.bank_gl]["debit"], 97.0)
		self.assertAlmostEqual(by_account[self.fee]["debit"], 2.5)
		self.assertAlmostEqual(by_account[self.tax]["debit"], 0.5)

	def test_payout_taking_money_back_books_on_the_right_sides(self):
		"""Rejected debits can outweigh the payments: the gateway then debits the bank account.

		Payments 20.00, rejected debits -465.60 + 465.60 already netted out by the gateway leave
		20.00 - 24.97 of fees = -4.97 on the bank line.
		"""
		payout = self._make_payout(
			"po_negative_1",
			[
				{"item_type": "Payment", "gross_amount": 485.60, "net_amount": 485.60},
				{"item_type": "Dispute", "gross_amount": -465.60, "net_amount": -465.60},
				{"item_type": "Fees", "gross_amount": 0, "fee_amount": 24.97, "net_amount": -24.97},
			],
		)
		payout.raw_payload = frappe.as_json({"settlement_fees": {"ht": 20.81, "vat": 4.16}})
		payout.save(ignore_permissions=True)
		payout.submit()

		je = frappe.get_doc("Journal Entry", payout.journal_entry)
		by_account = {}
		for row in je.accounts:
			self.assertGreaterEqual(flt(row.debit_in_account_currency), 0)
			self.assertGreaterEqual(flt(row.credit_in_account_currency), 0)
			by_account[row.account] = flt(row.debit_in_account_currency) - flt(row.credit_in_account_currency)

		self.assertAlmostEqual(flt(je.total_debit), flt(je.total_credit))
		self.assertAlmostEqual(by_account[self.bank_gl], -4.97)
		self.assertAlmostEqual(by_account[self.clearing], -20.0)
		self.assertAlmostEqual(by_account[self.fee], 20.81)
		self.assertAlmostEqual(by_account[self.tax], 4.16)

	def test_unmatched_item_credits_the_gateway_clearing_account(self):
		"""A payout item that matches no Payment Session Log must still balance.

		Its gateway reference finds no session, so it resolves no Mode of Payment and no clearing account —
		and real settlement files carry such lines routinely. A Lyra JRFI ``OTHER_OPERATIONS`` row is a
		wire-level adjustment, not a payment, and has no ORDER_ID to match on at all.

		Before the gateway fallback the credit line was dropped while ``net_amount`` still debited the bank
		with the whole wire, and the Journal Entry refused to balance.
		"""
		payout = self._make_payout(
			"po_unmatched_1",
			[
				{"gross_amount": 100, "fee_amount": 3, "net_amount": 97, "gateway_reference": "ch_matched_1"},
				{"mode_of_payment": None, "gross_amount": 0.12, "fee_amount": 0, "net_amount": 0.12},
			],
		)
		payout.submit()

		je = frappe.get_doc("Journal Entry", payout.journal_entry)
		self.assertAlmostEqual(flt(je.total_debit), flt(je.total_credit))
		self.assertAlmostEqual(flt(je.total_debit), 100.12)

		credited = sum(
			flt(row.credit_in_account_currency) for row in je.accounts if row.account == self.clearing
		)
		debited = sum(
			flt(row.debit_in_account_currency) for row in je.accounts if row.account == self.bank_gl
		)
		self.assertAlmostEqual(credited, 100.12)
		self.assertAlmostEqual(debited, 97.12)

	def test_payout_links_session_logs(self):
		psl = frappe.new_doc("Payment Session Log")
		psl.gateway_reference = "ch_link_1"
		psl.mode_of_payment = MODE
		psl.insert(ignore_permissions=True)

		payout = self._make_payout(
			"po_test_2",
			[
				{
					"payment_session_log": psl.name,
					"gross_amount": 50,
					"fee_amount": 1.2,
					"net_amount": 48.8,
					"gateway_reference": "ch_link_1",
				}
			],
		)
		payout.submit()

		psl.reload()
		self.assertEqual(psl.payout, payout.name)

		# Cancelling the payout unlinks the session and cancels the journal entry.
		payout.cancel()
		psl.reload()
		self.assertFalse(psl.payout)
		self.assertEqual(frappe.db.get_value("Journal Entry", payout.journal_entry, "docstatus"), 2)

	def test_sync_payouts_books_each_payout_once(self):
		"""Regression for #39: a real sync_payouts submission must book exactly one entry, not two."""
		from payments.payment_gateways.doctype.stripe_settings.stripe_controller import StripeController

		payout = self._make_payout(
			"po_once_1",
			[{"gross_amount": 100, "fee_amount": 3, "net_amount": 97, "gateway_reference": "ch_once_1"}],
		)

		settings = MagicMock()
		settings.stripe.Payout.list.return_value = {"data": [{"id": "po_once_1"}]}
		controller = StripeController(payout.payment_gateway, settings=settings)

		with (
			patch.object(controller, "_fetch_payout", return_value={"gateway_payout_id": "po_once_1"}),
			patch("payments.payouts.create_payout_from_data", return_value=payout.name),
		):
			controller.sync_payouts()

		payout.reload()
		self.assertEqual(payout.docstatus, 1)
		self.assertTrue(payout.journal_entry)

		# book_payout_journal_entry stamps the payout id on cheque_no, so one entry means one booking.
		booked = frappe.get_all(
			"Journal Entry", filters={"cheque_no": "po_once_1", "docstatus": 1}, pluck="name"
		)
		self.assertEqual(booked, [payout.journal_entry])

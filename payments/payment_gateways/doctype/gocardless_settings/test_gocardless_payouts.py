# Copyright (c) 2026, Dokos SAS and contributors
# For license information, please see license.txt

"""GoCardless payout ingestion, against a mocked GoCardless API."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import flt

from payments.payment_gateways.doctype.gocardless_settings.gocardless_controller import (
	GoCardlessController,
)

GATEWAY = "_Test GoCardless Payouts"
COMPANY = "_Test Company"
SYNC = "payments.payment_gateways.doctype.gocardless_settings.gocardless_payout_sync"


def payout(id="PO_1", amount=9000, currency="EUR", arrival_date="2026-03-02"):
	return SimpleNamespace(
		id=id, amount=amount, currency=currency, arrival_date=arrival_date, reference="REF", status="paid"
	)


def item(type, amount, payment=None, refund=None, taxes=()):
	links = SimpleNamespace(payment=payment, refund=refund)
	return SimpleNamespace(type=type, amount=str(amount), links=links, taxes=list(taxes))


def payment_items(payment="PM_1"):
	"""A 100.00 payment, its 1.20 fee (0.20 VAT) and a 9.00 refund: the payout is 89.80."""
	return [
		item("payment_paid_out", 10000, payment=payment),
		item("gocardless_fee", -120, payment=payment, taxes=[{"amount": -20}]),
		item("payment_refunded", -900, payment="PM_refunded"),
	]


class TestGoCardlessPayouts(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.in_test = True
		if not frappe.db.exists("Payment Gateway", GATEWAY):
			frappe.get_doc(
				{"doctype": "Payment Gateway", "gateway": GATEWAY, "gateway_settings": "GoCardless Settings"}
			).insert(ignore_permissions=True)

	def setUp(self):
		frappe.db.delete("Payment Reconciliation Issue", {"payment_gateway": GATEWAY})
		frappe.db.delete("Payout", {"payment_gateway": GATEWAY})
		frappe.db.delete("Payment Session Log", {"payment_gateway": GATEWAY})
		# The gateway has no Payment Gateway Account, and a test site has no default company.
		self.enterContext(patch("payments.payouts._gateway_company", return_value=COMPANY))

	def _controller(self, payouts=(), items_by_payout=None):
		"""A controller whose GoCardless account holds the given payouts and payout items."""
		items_by_payout = items_by_payout or {}
		settings = MagicMock()
		settings.client.payouts.all.return_value = list(payouts)
		settings.client.payouts.get.side_effect = lambda id: next(p for p in payouts if p.id == id)
		settings.client.payout_items.all.side_effect = lambda params: iter(items_by_payout[params["payout"]])
		return GoCardlessController(GATEWAY, settings=settings), settings

	def _psl(self, **kwargs):
		psl = frappe.new_doc("Payment Session Log")
		psl.payment_gateway = GATEWAY
		for key, value in kwargs.items():
			setattr(psl, key, value)
		psl.insert(ignore_permissions=True)
		return psl

	# ---- _fetch_payout --------------------------------------------------
	def test_fetch_payout_maps_payments_fees_and_refunds(self):
		controller, _settings = self._controller([payout(amount=8980)], {"PO_1": payment_items()})

		data = controller._fetch_payout("PO_1")

		by_type = {row["item_type"]: row for row in data["items"]}
		self.assertEqual(data["gateway_payout_id"], "PO_1")
		self.assertEqual(data["currency"], "EUR")
		self.assertEqual(str(data["payout_date"]), "2026-03-02")
		self.assertFalse(data["discrepancy"])
		self.assertEqual(by_type["Payment"]["gateway_reference"], "PM_1")
		self.assertEqual(by_type["Payment"]["gross_amount"], 100.0)
		self.assertEqual(by_type["Fees"]["fee_amount"], 1.2)
		self.assertEqual(by_type["Fees"]["tax_amount"], 0.2)
		self.assertEqual(by_type["Fees"]["net_amount"], -1.2)
		self.assertEqual(by_type["Refund"]["gross_amount"], -9.0)
		self.assertEqual(data["net_amount"], 89.8)
		self.assertEqual(data["declared_net_amount"], 89.8)
		self.assertEqual(flt(data["total_fees"]), 1.2)

	def test_fetch_payout_matches_items_to_the_session_by_payment_id(self):
		psl = self._psl(gateway_reference="PM_1")
		controller, _settings = self._controller([payout(amount=8980)], {"PO_1": payment_items()})

		items = controller._fetch_payout("PO_1")["items"]

		self.assertEqual(items[0]["payment_session_log"], psl.name)
		self.assertIsNone(items[2]["payment_session_log"])

	def test_fetch_payout_flags_a_charged_back_payment(self):
		controller, _settings = self._controller(
			[payout(amount=-1000)], {"PO_1": [item("payment_charged_back", -1000, payment="PM_2")]}
		)

		(row,) = controller._fetch_payout("PO_1")["items"]

		self.assertEqual(row["item_type"], "Dispute")
		self.assertEqual(row["gross_amount"], -10.0)
		self.assertEqual(row["issue"][0], "Chargeback")

	def test_fetch_payout_adds_an_adjustment_for_an_unexplained_gap(self):
		controller, _settings = self._controller([payout(amount=9000)], {"PO_1": payment_items()})

		data = controller._fetch_payout("PO_1")

		self.assertTrue(data["discrepancy"])
		gap = data["items"][-1]
		self.assertEqual((gap["item_type"], gap["gross_amount"]), ("Adjustment", 0.2))
		self.assertEqual(gap["issue"][0], "Payout Discrepancy")

	# ---- sync_payouts ---------------------------------------------------
	def _sync(self, controller):
		with (
			patch.object(controller, "_payout_floor", return_value=1767225600),
			patch(f"{SYNC}.submit_payout") as submit,
			patch.object(controller, "_settle_missing_payment_entry", return_value=None),
		):
			controller.sync_payouts()
		return submit

	def test_sync_payouts_ingests_a_paid_payout_once(self):
		self._psl(gateway_reference="PM_1")
		controller, settings = self._controller([payout(amount=8980)], {"PO_1": payment_items()})

		submit = self._sync(controller)
		submit_after_rerun = self._sync(controller)

		created = frappe.get_all("Payout", {"payment_gateway": GATEWAY, "gateway_payout_id": "PO_1"})
		self.assertEqual(len(created), 1)
		self.assertEqual(submit.call_count, 1)
		self.assertEqual(submit_after_rerun.call_count, 1)  # the draft is submitted again, never duplicated
		self.assertEqual(settings.client.payouts.all.call_args.kwargs["params"]["status"], "paid")

	def test_sync_payouts_skips_a_payout_already_booked(self):
		controller, _settings = self._controller([payout()], {"PO_1": []})

		with (
			patch.object(controller, "_payout_floor", return_value=1767225600),
			patch("frappe.db.exists", return_value=True),
			patch.object(controller, "_ingest_payout") as ingest,
		):
			controller.sync_payouts()

		ingest.assert_not_called()

	def test_sync_payouts_does_nothing_before_the_first_session(self):
		controller, settings = self._controller([payout()], {"PO_1": []})

		with patch.object(controller, "_payout_floor", return_value=None):
			controller.sync_payouts()

		settings.client.payouts.all.assert_not_called()

	def test_a_failing_payout_is_logged_and_the_next_one_is_ingested(self):
		controller, _settings = self._controller([payout("PO_1"), payout("PO_2")], {})
		ingested = []

		def ingest(remote):
			if remote.id == "PO_1":
				raise frappe.ValidationError
			ingested.append(remote.id)

		with (
			patch.object(controller, "_payout_floor", return_value=1767225600),
			patch.object(controller, "_ingest_payout", side_effect=ingest),
			patch("frappe.log_error") as log_error,
		):
			controller.sync_payouts()

		self.assertEqual(ingested, ["PO_2"])
		log_error.assert_called_once()

	# ---- payments paid out without a Payment Entry ----------------------
	def test_missing_payment_entry_is_settled_through_the_reconciler(self):
		psl = self._psl(gateway_reference="PM_1")
		controller, _settings = self._controller()

		with (
			patch.object(controller, "reconcile") as reconcile,
			patch("frappe.db.exists", return_value=False),
		):
			controller._settle_missing_payment_entry("PM_1")

		reconcile.assert_called_once()
		self.assertEqual(reconcile.call_args.args[0].name, psl.name)
		self.assertEqual(reconcile.call_args.kwargs, {"source": "payout"})

	def test_payment_with_an_existing_entry_is_left_alone(self):
		self._psl(gateway_reference="PM_1")
		controller, _settings = self._controller()

		# Reconciled and cancelled entries count too: only the lookup on reference_no matters.
		with (
			patch.object(controller, "reconcile") as reconcile,
			patch.object(controller, "_settle_from_metadata") as from_metadata,
			patch("frappe.db.exists", return_value=True),
		):
			self.assertIsNone(controller._settle_missing_payment_entry("PM_1"))

		reconcile.assert_not_called()
		from_metadata.assert_not_called()

	def test_session_with_a_payment_entry_is_not_settled_again(self):
		psl = self._psl(gateway_reference="PM_1")
		psl.db_set("payment_entry", "ACC-PAY-0001")
		controller, _settings = self._controller()

		with patch.object(controller, "reconcile") as reconcile:
			controller._settle_missing_payment_entry("PM_1")

		reconcile.assert_not_called()

	def test_payment_without_session_is_settled_from_its_metadata(self):
		controller, settings = self._controller()
		settings.client.payments.get.return_value = SimpleNamespace(
			metadata={"reference_doctype": "Payment Request", "reference_name": "PR-1"}
		)
		reference = MagicMock()

		with (
			patch("frappe.db.exists", side_effect=lambda doctype, *args: doctype != "Payment Entry"),
			patch("frappe.get_doc", return_value=reference) as get_doc,
		):
			controller._settle_missing_payment_entry("PM_9")

		get_doc.assert_called_once_with("Payment Request", "PR-1")
		reference.run_method.assert_called_once_with(
			"on_payment_authorized", status="Paid", reference_no="PM_9"
		)

	def test_payment_without_reference_metadata_is_skipped(self):
		controller, settings = self._controller()
		settings.client.payments.get.return_value = SimpleNamespace(metadata={})

		with patch("frappe.get_doc") as get_doc:
			self.assertIsNone(controller._settle_missing_payment_entry("PM_9"))

		get_doc.assert_not_called()

	def test_failed_settlement_is_logged_and_does_not_stop_the_payout(self):
		self._psl(gateway_reference="PM_1")
		controller, _settings = self._controller()

		with (
			patch.object(controller, "reconcile", side_effect=frappe.ValidationError),
			patch("frappe.log_error") as log_error,
		):
			self.assertIsNone(controller._settle_missing_payment_entry("PM_1"))

		log_error.assert_called_once()

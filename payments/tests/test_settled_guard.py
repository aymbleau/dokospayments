# Copyright (c) 2026, Dokos SAS and contributors
# For license information, please see license.txt

"""A settled payment link must never open a second checkout."""

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from payments.controllers import PaymentController
from payments.utils.settled import is_already_paid
from payments.www.payments import index

PR = "_test-pr-settled"


class TestIsAlreadyPaid(FrappeTestCase):
	def test_missing_reference_is_not_paid(self):
		self.assertFalse(is_already_paid("Payment Request", "_does-not-exist"))
		self.assertFalse(is_already_paid(None, None))

	def test_payment_request_status(self):
		for status, paid in (("Paid", True), ("Completed", True), ("Requested", False), ("Initiated", False)):
			with _payment_request(status):
				self.assertEqual(is_already_paid("Payment Request", PR), paid, status)

	def test_document_without_outstanding_is_not_paid(self):
		self.assertFalse(is_already_paid("User", "Administrator"))


class TestPaymentPageGuard(FrappeTestCase):
	def test_paid_request_does_not_open_checkout(self):
		with _payment_request("Paid"), _portal(PR) as get_payment_url:
			with self.assertRaises(frappe.Redirect):
				index.get_context(frappe._dict())

		get_payment_url.assert_not_called()
		self.assertIn("/message", frappe.local.flags.redirect_location)

	def test_unpaid_request_still_redirects_to_gateway(self):
		with _payment_request("Requested"), _portal(PR) as get_payment_url:
			with self.assertRaises(frappe.Redirect):
				index.get_context(frappe._dict())

		get_payment_url.assert_called_once()
		self.assertEqual(frappe.local.flags.redirect_location, "https://gateway.test/checkout")

	def test_get_payment_url_refuses_paid_request(self):
		doc = MagicMock(doctype="Payment Request", docstatus=1)
		doc.name = PR
		with _payment_request("Paid"), patch("frappe.get_doc", return_value=doc):
			url = index.get_payment_url(mode_of_payment="Card", link=PR)

		doc.db_set.assert_not_called()
		self.assertIn("/message", url)


class TestInitiateGuard(FrappeTestCase):
	def test_initiate_refuses_paid_reference(self):
		tx_data = frappe._dict(reference_doctype="Payment Request", reference_docname=PR, amount=10)
		with _payment_request("Paid"), patch.object(PaymentController, "for_gateway") as for_gateway:
			with self.assertRaises(frappe.ValidationError):
				PaymentController.initiate(tx_data, "_Test Gateway")

		for_gateway.assert_not_called()


@contextmanager
def _payment_request(status):
	"""Pretend a submitted Payment Request named PR exists with ``status``."""
	exists = frappe.db.exists
	get_value = frappe.db.get_value

	def _exists(doctype, name=None, *args, **kwargs):
		if doctype == "Payment Request":
			return PR if name in (PR, {"payment_key": PR}) else None
		return exists(doctype, name, *args, **kwargs)

	def _get_value(doctype, *args, **kwargs):
		if doctype == "Payment Request":
			return status
		return get_value(doctype, *args, **kwargs)

	with (
		patch("frappe.db.exists", side_effect=_exists),
		patch("frappe.db.get_value", side_effect=_get_value),
	):
		yield


@contextmanager
def _portal(payment_key):
	"""Open the payment page for ``payment_key`` with a single mode of payment."""
	doc = MagicMock(doctype="Payment Request", docstatus=1, company="_Test Company")
	doc.name = PR
	doc.get.side_effect = lambda key, default=None: "_Test Gateway" if key == "payment_gateway" else None
	with (
		patch.dict(frappe.form_dict, {"link": payment_key}),
		patch("frappe.get_doc", return_value=doc),
		patch.object(
			index, "get_modes_of_payment", return_value=[frappe._dict(name="Card", payment_gateway="gw")]
		),
		patch.object(
			index, "_get_payment_url", return_value="https://gateway.test/checkout"
		) as get_payment_url,
		patch("frappe.db.commit"),
	):
		yield get_payment_url

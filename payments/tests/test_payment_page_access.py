# Copyright (c) 2026, Dokos SAS and contributors
# For license information, please see license.txt

"""The payment page endpoint must only act on the document its payment link belongs to."""

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from payments.www.payments import index

PAYMENT_KEY = "_test-payment-key"
PR = "_test-pr-access"
MODES = [frappe._dict(name="Card", payment_gateway="_Test Gateway")]


class TestPaymentUrlAccess(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Guest")

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_payment_key_starts_the_payment(self):
		with _site() as doc:
			url = index.get_payment_url(mode_of_payment="Card", link=PAYMENT_KEY)

		self.assertEqual(url, "https://gateway.test/checkout")
		doc.db_set.assert_any_call("mode_of_payment", "Card")
		doc.db_set.assert_any_call("payment_gateway", "_Test Gateway")
		doc.get_payment_url.assert_called_once_with("_Test Gateway")

	def test_wrong_payment_key_is_refused(self):
		with _site() as doc, self.assertRaises(frappe.PermissionError):
			index.get_payment_url(mode_of_payment="Card", link="_wrong-key")

		doc.db_set.assert_not_called()

	def test_forged_reference_is_refused(self):
		"""A doctype and name without the payment key need read access to the document."""
		with _site() as doc:
			for doctype, name in (("Payment Request", PR), ("Sales Invoice", "_any"), ("User", "Guest")):
				with self.subTest(doctype=doctype), self.assertRaises(frappe.PermissionError):
					index.get_payment_url(doctype, name, "Card")

		doc.db_set.assert_not_called()

	def test_readable_reference_is_accepted(self):
		with _site(readable=True) as doc:
			url = index.get_payment_url("Payment Request", PR, "Card")

		self.assertEqual(url, "https://gateway.test/checkout")
		doc.db_set.assert_any_call("mode_of_payment", "Card")

	def test_mode_of_payment_not_offered_is_refused(self):
		with _site() as doc, self.assertRaises(frappe.PermissionError):
			index.get_payment_url(mode_of_payment="Other", link=PAYMENT_KEY)

		doc.db_set.assert_not_called()

	def test_draft_document_is_refused(self):
		with _site(docstatus=0) as doc, self.assertRaises(frappe.PermissionError):
			index.get_payment_url(mode_of_payment="Card", link=PAYMENT_KEY)

		doc.db_set.assert_not_called()


@contextmanager
def _site(readable=False, docstatus=1):
	"""Pretend a Payment Request PR with key PAYMENT_KEY exists and the gateway is a v1 one."""
	doc = MagicMock(doctype="Payment Request", docstatus=docstatus, company="_Test Company")
	doc.name = PR
	doc.get.return_value = None
	doc.get_payment_url.return_value = "https://gateway.test/checkout"
	exists = frappe.db.exists

	def _exists(doctype, name=None, *args, **kwargs):
		if doctype == "Payment Request":
			return PR if name in (PR, {"payment_key": PAYMENT_KEY}) else None
		if doctype == "DocType":
			return exists(doctype, name, *args, **kwargs)
		return name

	def _get_doc(doctype, name=None, *args, **kwargs):
		if (doctype, name) == ("Payment Request", PR):
			return doc
		return MagicMock(doctype=doctype, docstatus=1, name=name)

	with (
		patch("frappe.db.exists", side_effect=_exists),
		patch("frappe.get_doc", side_effect=_get_doc),
		patch("frappe.has_permission", return_value=readable),
		patch("frappe.has_website_permission", return_value=False),
		patch.object(index, "get_modes_of_payment", return_value=MODES),
		patch.object(index, "is_already_paid", return_value=False),
		patch("payments.utils.is_v2_gateway", return_value=False),
	):
		yield doc

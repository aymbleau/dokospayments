# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

import pathlib
import re

from frappe.tests.utils import FrappeTestCase

import payments
from payments.reference_document import is_registered_reference


class TestReferenceProtocol(FrappeTestCase):
	def test_payments_does_not_import_webshop(self):
		"""Hard invariant: the payments app must be usable without webshop, so it imports nothing
		from it. Webshop plugs in via the payment_reference_doctypes hook instead."""
		root = pathlib.Path(payments.__file__).parent
		pattern = re.compile(r"^\s*(?:from|import)\s+webshop\b", re.MULTILINE)
		offenders = [
			str(path.relative_to(root))
			for path in root.rglob("*.py")
			if pattern.search(path.read_text(encoding="utf-8"))
		]
		self.assertEqual(offenders, [], f"payments must not import webshop: {offenders}")

	def test_payment_request_is_registered_reference(self):
		# ERPNext registers Payment Request via the payment_reference_doctypes hook.
		self.assertTrue(is_registered_reference("Payment Request"))
		self.assertFalse(is_registered_reference("Not A Reference Doctype"))
		self.assertFalse(is_registered_reference(None))

	def test_payment_request_implements_protocol(self):
		import frappe

		from payments.reference_document import PaymentReferenceDocument

		pr = frappe.new_doc("Payment Request")
		# Structural (runtime_checkable) protocol check — the methods exist.
		self.assertIsInstance(pr, PaymentReferenceDocument)
		for method in ("get_tx_data", "on_payment_paid", "on_payment_failed"):
			self.assertTrue(callable(getattr(pr, method, None)), method)

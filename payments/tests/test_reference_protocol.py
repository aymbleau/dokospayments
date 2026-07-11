# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

import pathlib
import re
from unittest.mock import patch

from frappe.tests.utils import FrappeTestCase

import payments
from payments.reference_document import PaymentReferenceDocument, is_registered_reference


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

	def test_is_registered_reference_reads_the_hook(self):
		# Test the mechanism, not a specific app's registration: is_registered_reference reflects the
		# payment_reference_doctypes hook. (ERPNext/webshop register their own doctypes via it.)
		with patch("frappe.get_hooks", return_value={"Some Reference": ["dotted.Handler"]}):
			self.assertTrue(is_registered_reference("Some Reference"))
			self.assertFalse(is_registered_reference("Unregistered Doctype"))
		self.assertFalse(is_registered_reference(None))

	def test_protocol_is_structurally_checkable(self):
		# The runtime-checkable protocol matches any doc exposing the contract — no erpnext dependency.
		class _StubReference:
			def get_tx_data(self):
				...

			def on_payment_paid(self, psl):
				...

			def on_payment_failed(self, psl):
				...

			def on_payment_refunded(self, psl, amount):
				...

			def get_redirection(self, psl=None):
				...

		class _NotAReference:
			pass

		self.assertIsInstance(_StubReference(), PaymentReferenceDocument)
		self.assertNotIsInstance(_NotAReference(), PaymentReferenceDocument)

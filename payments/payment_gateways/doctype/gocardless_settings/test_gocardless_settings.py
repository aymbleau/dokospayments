# Copyright (c) 2018, Frappe Technologies and Contributors
# See license.txt


import datetime
from unittest.mock import MagicMock

import frappe

from payments.payment_gateways.doctype.gocardless_settings.gocardless_settings import (
	GoCardlessSettings,
)
from payments.tests.utils import PaymentsTestSuite


class TestGoCardlessSettings(PaymentsTestSuite):
	def test_webhook_url_points_to_this_account(self):
		settings = frappe.new_doc("GoCardless Settings")
		self.assertIsNone(settings.webhook_url)

		settings.name = "My Account"
		settings.set("__islocal", 0)
		self.assertEqual(
			settings.webhook_url,
			frappe.utils.get_url(
				"/api/method/payments.payment_gateways.doctype.gocardless_settings.webhooks?account=My%20Account"
			),
		)


class TestGoCardlessChargeDate(PaymentsTestSuite):
	"""Regression guard for the charge-date comparison in `immediate_payment_processing`.

	`transaction_date` arrives as a `str` from callers holding a freshly built Payment Request,
	and as a `datetime.date` once the document has been reloaded from the database — which is
	what the Subscription flow does. `mandate.next_possible_charge_date` is always an ISO string
	from the GoCardless API. Comparing the two raised a TypeError that the bare `except Exception`
	turned into an Error Log, so every subscription-driven direct debit silently stopped.
	"""

	def _settings(self, next_possible_charge_date="2026-08-07"):
		settings = frappe.new_doc("GoCardless Settings")  # `is_new()`, so no client is initialised
		settings.client = MagicMock()
		settings.check_mandate_validity = lambda customer=None: GoCardlessSettings._MandateValidity(
			"MD00224YW7H476", next_possible_charge_date
		)
		return settings

	def _charge(self, settings, transaction_date):
		result = settings.immediate_payment_processing(
			reference="ACC-PRQ-2026-08-06-00002",
			customer="_Test Customer",
			amount=22.8,
			currency="EUR",
			description="Subscription",
			metadata={"reference_doctype": "Payment Request", "reference_name": "ACC-PRQ-2026-08-06-00002"},
			transaction_date=transaction_date,
		)
		# A swallowed exception returns None without ever reaching the API.
		self.assertIsNotNone(result)
		self.assertTrue(settings.client.payments.create.called)
		return settings.client.payments.create.call_args.kwargs["params"]

	def test_date_transaction_date_takes_mandate_date(self):
		"""The reloaded-document case that broke in production."""
		settings = self._settings()
		params = self._charge(settings, datetime.date(2026, 8, 6))

		self.assertEqual(params["charge_date"], "2026-08-07")
		# `params` is JSON-serialised as-is by gocardless_pro, so a date object would fail there too.
		self.assertIsInstance(params["charge_date"], str)
		self.assertEqual(params["links"], {"mandate": "MD00224YW7H476"})

	def test_str_transaction_date_still_supported(self):
		"""The in-memory-document case, which kept working and must not regress."""
		settings = self._settings()
		params = self._charge(settings, "2026-08-06")

		self.assertEqual(params["charge_date"], "2026-08-07")
		self.assertIsInstance(params["charge_date"], str)

	def test_later_transaction_date_wins_over_mandate_date(self):
		settings = self._settings()
		params = self._charge(settings, datetime.date(2026, 9, 1))

		self.assertEqual(params["charge_date"], "2026-09-01")

	def test_missing_next_possible_charge_date_falls_back_to_transaction_date(self):
		"""A mandate awaiting customer approval may not expose a next possible charge date."""
		settings = self._settings(next_possible_charge_date=None)
		params = self._charge(settings, datetime.date(2026, 8, 6))

		self.assertEqual(params["charge_date"], "2026-08-06")
		self.assertEqual(params["links"], {"mandate": "MD00224YW7H476"})

	def test_no_valid_mandate_raises(self):
		"""The ValidationError must reach the caller instead of being swallowed as a log."""
		settings = frappe.new_doc("GoCardless Settings")
		settings.client = MagicMock()
		settings.check_mandate_validity = lambda customer=None: None

		with self.assertRaises(frappe.ValidationError):
			settings.immediate_payment_processing(
				reference="ACC-PRQ-2026-08-06-00002",
				customer="_Test Customer",
				amount=22.8,
				currency="EUR",
				description="Subscription",
				metadata={},
				transaction_date=datetime.date(2026, 8, 6),
			)
		self.assertFalse(settings.client.payments.create.called)

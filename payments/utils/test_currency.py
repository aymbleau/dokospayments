# Copyright (c) 2026, Dokos SAS and contributors
# License: MIT. See LICENSE

from frappe.tests import UnitTestCase

from payments.utils.currency import currency_exponent, from_minor_units, to_minor_units


class TestCurrencyExponent(UnitTestCase):
	def test_exponent_per_currency_family(self):
		self.assertEqual(currency_exponent("EUR"), 2)
		self.assertEqual(currency_exponent("USD"), 2)
		self.assertEqual(currency_exponent("JPY"), 0)
		self.assertEqual(currency_exponent("KRW"), 0)
		self.assertEqual(currency_exponent("KWD"), 3)
		self.assertEqual(currency_exponent("BHD"), 3)

	def test_exponent_is_case_insensitive(self):
		self.assertEqual(currency_exponent("jpy"), 0)

	def test_unknown_and_missing_currencies_fall_back_to_two(self):
		self.assertEqual(currency_exponent("ZZZ"), 2)
		self.assertEqual(currency_exponent(""), 2)
		self.assertEqual(currency_exponent(None), 2)


class TestMinorUnits(UnitTestCase):
	def test_to_minor_units_scales_by_the_currency_exponent(self):
		self.assertEqual(to_minor_units(50.00, "EUR"), 5000)
		self.assertEqual(to_minor_units(9.90, "EUR"), 990)
		# JPY has no minor unit: the amount is already integral.
		self.assertEqual(to_minor_units(500, "JPY"), 500)
		# KWD has three decimal places.
		self.assertEqual(to_minor_units(1.234, "KWD"), 1234)

	def test_to_minor_units_rounds_instead_of_truncating(self):
		# 8.35 * 100 is 834.9999999999999, and truncating charges a cent short.
		self.assertEqual(to_minor_units(8.35, "EUR"), 835)

	def test_from_minor_units_is_the_inverse(self):
		self.assertEqual(from_minor_units(5000, "EUR"), 50.0)
		self.assertEqual(from_minor_units(500, "JPY"), 500.0)
		self.assertEqual(from_minor_units(1234, "KWD"), 1.234)

	def test_round_trip_preserves_the_amount(self):
		for currency, amount in (("EUR", 99.99), ("JPY", 1250), ("KWD", 12.345)):
			with self.subTest(currency=currency):
				self.assertEqual(from_minor_units(to_minor_units(amount, currency), currency), amount)

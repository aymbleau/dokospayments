# Copyright (c) 2024, Frappe Technologies and Contributors
# For license information, please see license.txt

# import frappe
from payments.tests.utils import PaymentsTestSuite
from frappe.tests import UnitTestCase


# On IntegrationTestCase, the doctype test records and all
# link-field test record dependencies are recursively loaded
# Use these module variables to add/remove to/from that list
EXTRA_TEST_RECORD_DEPENDENCIES = []  # eg. ["User"]
IGNORE_TEST_RECORD_DEPENDENCIES = []  # eg. ["User"]


class UnitTestSumupSettings(UnitTestCase):
	"""
	Unit tests for SumupSettings.
	Use this class for testing individual functions and methods.
	"""

	pass


class IntegrationTestSumupSettings(PaymentsTestSuite):
	"""
	Integration tests for SumupSettings.
	Use this class for testing interactions between multiple components.
	"""

	pass

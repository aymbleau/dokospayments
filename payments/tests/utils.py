# Copyright (c) 2025, Frappe Technologies and Contributors
# For license information, please see license.txt

import frappe
from erpnext.tests.utils import ERPNextTestSuite

from payments.utils.utils import make_custom_fields

class BootStrapTestData:
	def __init__(self):
		make_custom_fields()
		frappe.db.commit()

BootStrapTestData()

class PaymentsTestSuite(ERPNextTestSuite):
	"""Base class for Payments integration test suites"""
	pass

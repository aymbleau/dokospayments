
# Copyright (c) 2026, Frappe Technologies, Dokos SAS and Contributors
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
	"""Class for creating Payments test records"""

	pass

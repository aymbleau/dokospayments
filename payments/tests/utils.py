# Copyright (c) 2026, Frappe Technologies, Dokos SAS and Contributors
# For license information, please see license.txt

from contextlib import contextmanager
from unittest.mock import patch

import frappe
from erpnext.tests.utils import ERPNextTestSuite

from payments.utils.utils import make_custom_fields


@contextmanager
def settlement_in_transaction():
	"""Run ``PaymentController._settle``'s commit/rollback against a savepoint.

	``_settle`` genuinely commits the money state and genuinely rolls a failed side-effect back —
	that isolation is what the guard *is*, so it cannot be stubbed out. Left alone in a test, though,
	its rollback would take the test case's own fixtures with it. A savepoint nests inside the
	transaction the test case owns and unwinds exactly the same way.
	"""
	rollback = frappe.db.rollback
	savepoint = "settlement_under_test"

	def _commit():
		frappe.db.savepoint(savepoint)

	def _rollback(**kwargs):
		rollback(save_point=kwargs.get("save_point") or savepoint)

	with patch("frappe.db.commit", _commit), patch("frappe.db.rollback", _rollback):
		yield


class BootStrapTestData:
	def __init__(self):
		make_custom_fields()
		# The custom fields have to outlive every test's rollback, or the first suite to roll back
		# takes them away from the rest of the run.
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit


BootStrapTestData()


class PaymentsTestSuite(ERPNextTestSuite):
	"""Class for creating Payments test records"""

	pass

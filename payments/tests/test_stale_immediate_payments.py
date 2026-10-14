# Copyright (c) 2026, Dokos SAS and contributors
# For license information, please see license.txt

"""An off-session charge that never fires leaves no trace anyone looks at.

The gateway controller logs the failure and returns nothing; the Payment Request just stays
`Requested` with no `transaction_reference`; and the Subscription scheduler swallows the resulting
exception into an Error Log titled after the subscription, not the payment. Nothing retries. On one
production site a GoCardless type error stayed invisible for five months and 60 uncollected direct
debits. `alert_on_stale_immediate_payments` is the daily job that breaks that silence.
"""

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils.logging import get_log_db

from payments.utils.utils import (
	alert_on_stale_immediate_payments,
	gateways_supporting_immediate_payment,
)


def _stale_rows():
	return [
		frappe._dict(
			name="ACC-PRQ-2026-08-06-00002",
			party="Kaleidoscoop",
			grand_total=22.8,
			currency="EUR",
			payment_gateway="GoCardless-Test",
		),
		frappe._dict(
			name="ACC-PRQ-2026-08-01-00007",
			party="Davron Translations",
			grand_total=1200.0,
			currency="EUR",
			payment_gateway="GoCardless-Test",
		),
	]


class TestGatewaysSupportingImmediatePayment(FrappeTestCase):
	def _gateway(self, name, gateway_settings):
		if frappe.db.exists("Payment Gateway", name):
			frappe.delete_doc("Payment Gateway", name, force=True)
		doc = frappe.get_doc(
			{"doctype": "Payment Gateway", "gateway": name, "gateway_settings": gateway_settings}
		)
		doc.insert(ignore_permissions=True)
		self.addCleanup(frappe.delete_doc, "Payment Gateway", doc.name, force=True)
		return doc.name

	def test_detects_gateway_whose_controller_can_charge(self):
		name = self._gateway("_Test Stale GoCardless", "GoCardless Settings")
		self.assertIn(name, gateways_supporting_immediate_payment())

	def test_ignores_gateway_without_settings_doctype(self):
		"""A gateway row with no settings has no controller to ask, and must not break the sweep."""
		name = self._gateway("_Test Stale Settingless", None)
		self.assertNotIn(name, gateways_supporting_immediate_payment())

	def test_ignores_disabled_gateway(self):
		name = self._gateway("_Test Stale Disabled", "GoCardless Settings")
		frappe.db.set_value("Payment Gateway", name, "disabled", 1)
		self.assertNotIn(name, gateways_supporting_immediate_payment())


class TestAlertOnStaleImmediatePayments(FrappeTestCase):
	def setUp(self):
		log_db = get_log_db()
		log_db.delete("Error Log", {"method": ("like", "%automatic payments were never triggered%")})
		log_db.commit()

	def _run(self, rows):
		real_get_all = frappe.get_all

		def only_stub_payment_requests(doctype, *args, **kwargs):
			# Everything else — Error Log insertion included — must keep hitting the real database.
			if doctype == "Payment Request":
				return rows
			return real_get_all(doctype, *args, **kwargs)

		with (
			patch(
				"payments.utils.utils.gateways_supporting_immediate_payment",
				return_value=["GoCardless-Test"],
			),
			patch("frappe.get_all", side_effect=only_stub_payment_requests),
			patch("frappe.utils.user.get_users_with_role", return_value=["Administrator"]),
			patch(
				"frappe.desk.doctype.notification_log.notification_log.enqueue_create_notification"
			) as notify,
		):
			alert_on_stale_immediate_payments()
		return notify

	def _logged(self):
		return frappe.get_all(
			"Error Log",
			filters={"method": ("like", "%automatic payments were never triggered%")},
			fields=["method", "error"],
		)

	def test_alerts_once_with_the_aggregate(self):
		notify = self._run(_stale_rows())

		logs = self._logged()
		self.assertEqual(len(logs), 1)
		self.assertIn("2 automatic payments were never triggered", logs[0].method)
		# The money and the customers are what make the alert actionable.
		self.assertIn("2 customers", logs[0].error)
		self.assertIn("Kaleidoscoop", logs[0].error)
		self.assertIn("Davron Translations", logs[0].error)
		# Every stuck reference is listed so it can be chased without another query.
		self.assertIn("ACC-PRQ-2026-08-06-00002", logs[0].error)
		self.assertIn("ACC-PRQ-2026-08-01-00007", logs[0].error)

		notify.assert_called_once()
		self.assertEqual(notify.call_args.args[0], ["Administrator"])
		self.assertEqual(notify.call_args.args[1]["type"], "Alert")
		self.assertEqual(notify.call_args.kwargs["dedupe_on"], ["subject"])

	def test_silent_when_nothing_is_stuck(self):
		"""No stale requests must mean no log and no notification — or the alert gets ignored."""
		notify = self._run([])

		self.assertEqual(self._logged(), [])
		notify.assert_not_called()

	def test_silent_when_no_gateway_can_charge_off_session(self):
		"""No such gateway means no query at all — the job must cost nothing on most sites."""
		real_get_all = frappe.get_all
		queried = []

		def record(doctype, *args, **kwargs):
			queried.append(doctype)
			return real_get_all(doctype, *args, **kwargs)

		with (
			patch("payments.utils.utils.gateways_supporting_immediate_payment", return_value=[]),
			patch("frappe.get_all", side_effect=record),
		):
			alert_on_stale_immediate_payments()

		self.assertNotIn("Payment Request", queried)
		self.assertEqual(self._logged(), [])

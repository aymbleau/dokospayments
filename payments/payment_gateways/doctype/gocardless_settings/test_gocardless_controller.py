# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

from unittest.mock import MagicMock

import frappe
from frappe.tests.utils import FrappeTestCase

from payments.payment_gateways.doctype.gocardless_settings.gocardless_controller import (
	GoCardlessController,
)
from payments.types import SessionStates

GATEWAY = "_Test GoCardless V2"


class TestGoCardlessController(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not frappe.db.exists("Payment Gateway", GATEWAY):
			frappe.get_doc(
				{"doctype": "Payment Gateway", "gateway": GATEWAY, "gateway_settings": "GoCardless Settings"}
			).insert(ignore_permissions=True)

	def setUp(self):
		frappe.db.delete("Payment Session Log Line")
		frappe.db.delete("Payment Session Log")

	def _psl(self, **kwargs):
		psl = frappe.new_doc("Payment Session Log")
		psl.payment_gateway = GATEWAY
		for k, v in kwargs.items():
			setattr(psl, k, v)
		psl.insert(ignore_permissions=True)
		return psl

	def test_is_v2_gateway(self):
		from payments.utils import is_v2_gateway

		self.assertTrue(is_v2_gateway(GATEWAY))

	def test_map_remote_state(self):
		c = GoCardlessController(GATEWAY, settings=None)
		self.assertEqual(c._map_remote_state({"action": "confirmed"}), SessionStates.PAID)
		self.assertEqual(c._map_remote_state({"action": "paid_out"}), SessionStates.PAID)
		self.assertEqual(c._map_remote_state({"action": "failed"}), SessionStates.FAILED)
		self.assertEqual(c._map_remote_state({"action": "charged_back"}), SessionStates.FAILED)
		self.assertEqual(c._map_remote_state({"action": "submitted"}), SessionStates.PROCESSING)

	def test_find_session_log_by_payment_link(self):
		psl = self._psl(gateway_reference="PM123")
		c = GoCardlessController(GATEWAY, settings=None)
		self.assertEqual(c.find_session_log({"links": {"payment": "PM123"}}), psl.name)
		self.assertIsNone(c.find_session_log({"links": {"payment": "PM_unknown"}}))

	def test_initiate_creates_redirect_flow(self):
		settings = MagicMock()
		settings.client.redirect_flows.create.return_value = MagicMock(
			id="RE123", redirect_url="https://pay.gocardless.test/x"
		)
		controller = GoCardlessController(GATEWAY, settings=settings)

		psl = self._psl(reference_doctype="User", reference_docname="Administrator")
		from payments.types import TxData

		tx = TxData(amount=50.0, currency="EUR", reference_doctype="User", reference_docname="Administrator")
		payload = controller._initiate(psl, tx)

		self.assertEqual(payload.gateway_reference, "RE123")
		self.assertEqual(payload.redirect_url, "https://pay.gocardless.test/x")
		params = settings.client.redirect_flows.create.call_args.kwargs["params"]
		self.assertEqual(params["session_token"], psl.correlation_id)
		self.assertEqual(params["metadata"]["psl"], psl.correlation_id)
		# Long (multi-day) escalation deadline for direct debits.
		psl.reload()
		self.assertEqual(psl.flow_type, "Mandated Charge")

	def test_complete_and_charge_submits_payment(self):
		settings = MagicMock()
		settings.client.redirect_flows.complete.return_value = MagicMock()
		settings.handle_redirect_flow.return_value = "PM123"
		controller = GoCardlessController(GATEWAY, settings=settings)

		psl = self._psl(reference_doctype="User", reference_docname="Administrator")
		controller.complete_and_charge(psl, "RE123")

		psl.reload()
		self.assertEqual(psl.gateway_reference, "PM123")
		# Direct debit is submitted and confirms asynchronously.
		self.assertEqual(psl.status, "Processing")
		settings.client.redirect_flows.complete.assert_called_once()

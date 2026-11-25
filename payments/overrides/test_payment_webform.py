# Copyright (c) 2026, Frappe Technologies and Contributors
# License: MIT. See LICENSE
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.website.doctype.web_form.web_form import WebForm, accept

from payments.overrides.payment_webform import PaymentWebForm


# @dokos: Dodock's own accept() binds the submission to the Web Form's doc_type and
# reaches payments through webform_validate_doc / webform_accept_doc, so payments
# does not wrap accept() and the payment decision never comes from the client.
class TestPaymentWebForm(IntegrationTestCase):
	def make_event_web_form(self):
		web_form = frappe.get_doc(
			{
				"doctype": "Web Form",
				"title": "_Test Payments Event Form",
				"route": "test-payments-event-form",
				"doc_type": "Event",
				"module": "Website",
				"published": 1,
				"login_required": 0,
				"web_form_fields": [
					{"fieldname": "subject", "fieldtype": "Data", "label": "Subject", "reqd": 1},
					{"fieldname": "description", "fieldtype": "Text", "label": "Description"},
					{"fieldname": "starts_on", "fieldtype": "Datetime", "label": "Starts On", "reqd": 1},
				],
			}
		).insert(ignore_permissions=True)
		self.addCleanup(frappe.delete_doc, "Web Form", web_form.name, force=True, ignore_permissions=True)
		return web_form

	def test_guest_cannot_choose_the_target_doctype(self):
		web_form = self.make_event_web_form()
		subject = "_Test Payments Web Form Target"
		frappe.set_user("Guest")
		self.addCleanup(frappe.set_user, "Administrator")

		with patch("frappe.utils.global_search.update_global_search"):
			doc = accept(
				web_form=web_form.name,
				data={
					"doctype": "ToDo",
					"subject": subject,
					"description": "Must be saved only as the configured Event",
					"starts_on": "2030-01-01 10:00:00",
				},
			)

		self.assertEqual(doc.doctype, "Event")
		self.assertEqual(doc.owner, "Guest")
		self.assertTrue(frappe.db.exists("Event", {"subject": subject}))
		self.assertFalse(
			frappe.db.exists("ToDo", {"description": "Must be saved only as the configured Event"})
		)

	def test_payment_redirect_follows_the_web_form_configuration(self):
		web_form = PaymentWebForm({"doctype": "Web Form", "accept_payment": 1})
		doc = frappe._dict(doctype="Event", name="EV-0001", flags=frappe._dict())

		with (
			patch.object(WebForm, "webform_accept_doc", autospec=True) as core_accept,
			patch.object(
				PaymentWebForm, "get_payment_gateway_url", return_value="https://pay.example/checkout"
			),
		):
			result = web_form.webform_accept_doc(doc)

		core_accept.assert_called_once_with(web_form, doc)
		self.assertTrue(doc.flags.in_payment_webform)
		self.assertEqual(result, {"redirect": "https://pay.example/checkout"})

	def test_non_payment_web_form_skips_payment_redirect(self):
		web_form = PaymentWebForm({"doctype": "Web Form", "accept_payment": 0})
		doc = frappe._dict(doctype="Event", name="EV-0001", flags=frappe._dict())

		with (
			patch.object(WebForm, "webform_accept_doc", autospec=True, return_value=doc),
			patch.object(PaymentWebForm, "get_payment_gateway_url") as payment_url,
		):
			result = web_form.webform_accept_doc(doc)

		self.assertIs(result, doc)
		payment_url.assert_not_called()

	def test_payment_validation_runs_once_after_submission_validation(self):
		web_form = PaymentWebForm({"doctype": "Web Form", "accept_payment": 1, "payment_gateway": "Gateway"})
		doc = MagicMock(doctype="Event")
		doc.get.return_value = None
		events = []

		with patch.object(WebForm, "validate_submission", autospec=True) as core_validation:
			core_validation.side_effect = lambda *args, **kwargs: events.append("core")
			doc.run_method.side_effect = lambda *args, **kwargs: events.append("payment")
			web_form.webform_validate_doc(doc)

		core_validation.assert_called_once_with(web_form, doc, uploaded_fields=None)
		doc.run_method.assert_called_once_with("validate_payment")
		self.assertEqual(events, ["core", "payment"])

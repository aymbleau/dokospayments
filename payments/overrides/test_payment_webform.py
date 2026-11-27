# Copyright (c) 2026, Frappe Technologies and Contributors
# License: MIT. See LICENSE
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.website.doctype.web_form.web_form import WebForm, accept

from payments.overrides.payment_webform import PaymentWebForm

# @dokos: upstream (frappe/payments#313) wraps Frappe's `accept` in a payments
# `accept` and adds a `validate_submission` override. Dodock does not route Web Form
# payments that way: its own `accept` reads the target doctype from the Web Form and
# calls the `webform_validate_doc` / `webform_accept_doc` hooks that PaymentWebForm
# overrides. These tests cover the same guarantees on the Dodock path.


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
				data=frappe.as_json(
					{
						"doctype": "ToDo",
						"subject": subject,
						"description": "Must be saved only as the configured Event",
						"starts_on": "2030-01-01 10:00:00",
					}
				),
			)

		self.assertEqual(doc.doctype, "Event")
		self.assertEqual(doc.owner, "Guest")
		self.assertTrue(frappe.db.exists("Event", {"subject": subject}))
		self.assertFalse(
			frappe.db.exists("ToDo", {"description": "Must be saved only as the configured Event"})
		)

	def test_payment_redirect_on_accept(self):
		web_form = PaymentWebForm({"doctype": "Web Form", "accept_payment": 1})
		doc = frappe._dict(doctype="Event", paid=0, flags=frappe._dict())

		with (
			patch.object(WebForm, "webform_accept_doc", autospec=True) as core_accept,
			patch.object(web_form, "get_payment_gateway_url", return_value="https://pay.example/checkout"),
		):
			result = web_form.webform_accept_doc(doc)

		core_accept.assert_called_once_with(web_form, doc)
		self.assertEqual(result, {"redirect": "https://pay.example/checkout"})

	def test_paid_document_skips_payment_redirect(self):
		web_form = PaymentWebForm({"doctype": "Web Form", "accept_payment": 1})
		doc = frappe._dict(doctype="Event", paid=1, flags=frappe._dict())

		with (
			patch("frappe.get_meta", return_value=MagicMock(has_field=lambda f: f == "paid")),
			patch.object(WebForm, "webform_accept_doc", autospec=True, return_value=None),
			patch.object(web_form, "get_payment_gateway_url") as get_url,
		):
			self.assertIsNone(web_form.webform_accept_doc(doc))

		get_url.assert_not_called()

	def test_non_payment_web_form_skips_payment_redirect(self):
		web_form = PaymentWebForm({"doctype": "Web Form", "accept_payment": 0})
		doc = frappe._dict(doctype="Event", paid=0, flags=frappe._dict())

		with (
			patch.object(WebForm, "webform_accept_doc", autospec=True, return_value=None),
			patch.object(web_form, "get_payment_gateway_url") as get_url,
		):
			self.assertIsNone(web_form.webform_accept_doc(doc))

		get_url.assert_not_called()

	def test_payment_validation_runs_once_after_core_validation(self):
		web_form = PaymentWebForm({"doctype": "Web Form", "accept_payment": 1})
		doc = MagicMock(doctype="Event", paid=0)
		events = []

		with (
			patch("frappe.get_meta", return_value=MagicMock(has_field=lambda f: False)),
			patch.object(WebForm, "validate_submission", autospec=True) as core_validation,
		):
			core_validation.side_effect = lambda *args, **kwargs: events.append("core")
			doc.run_method.side_effect = lambda *args, **kwargs: events.append("payment")
			web_form.flags.uploaded_fields = {"attachment"}
			web_form.webform_validate_doc(doc)

		core_validation.assert_called_once_with(web_form, doc, uploaded_fields={"attachment"})
		doc.run_method.assert_called_once_with("validate_payment")
		self.assertEqual(events, ["core", "payment"])

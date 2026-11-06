import os
from contextlib import contextmanager
from typing import TYPE_CHECKING
from urllib.parse import urlencode

import click
import frappe
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.model.document import Document
from frappe.utils import add_days, cstr, flt, nowdate

if TYPE_CHECKING:
	from erpnext.selling.doctype.payment_gateways_references.payment_gateways_references import (
		PaymentGatewaysReferences,
	)


class PaymentGatewayController(Document):
	def books_fees_at_payout(self) -> bool:
		"""True when this gateway is on v2, where a fee is booked from the payout, not the payment.

		ERPNext's ``PaymentRequest.create_payment_entry`` still calls ``get_payment_gateway_fees``,
		which asks the gateway what the transaction cost and folds it into the Payment Entry. That is
		the v1 model, and it is wrong twice over for a v2 gateway:

		- **It double-counts.** A v2 Payment Entry is booked *gross* against the clearing account, and
		  the payout's Journal Entry is what takes the fee back out. Adding the fee here too would
		  charge it twice — which is exactly the mess ``patches/v2_0/fix_stancer_fees.py`` had to
		  clean up.
		- **It cannot even ask.** It passes ``reference_no``, which on v2 is whatever the gateway
		  handed back at initiation — a Stripe *Checkout Session* (``cs_…``), a Stancer *payment
		  intent* (``pi_…``) — while ``get_transaction_fees`` is written for a charge id. On Stripe it
		  raises; on Stancer it 400s.

		So a v2 gateway reports no fee at payment time. The real one arrives with the payout, priced
		as the gateway actually settled it, which is the whole point of doing it there.
		"""
		from payments.controllers.payment_controller import get_v2_controller_class

		return get_v2_controller_class(self.doctype) is not None

	@staticmethod
	def no_transaction_fees():
		"""The "nothing to add here" answer to ``get_payment_gateway_fees``."""
		return frappe._dict(base_amount=None, fee_amount=0.0, tax_amount=None, exchange_rate=1)

	def finalize_request(self, reference_no=None):
		redirect_to = self.data.get("redirect_to")
		redirect_message = self.data.get("redirect_message")

		if self.flags.status_changed_to in ["Completed", "Autorized", "Pending"] and self.reference_document:
			custom_redirect_to = None
			try:
				custom_redirect_to = self.reference_document.run_method(
					"on_payment_authorized", self.flags.status_changed_to, reference_no
				)
			except Exception:
				frappe.log_error(frappe.get_traceback(), _("Payment custom redirect error"))

			if custom_redirect_to and custom_redirect_to != "no-redirection":
				redirect_to = custom_redirect_to

			redirect_url = self.redirect_url if self.get("redirect_url") else "/payment-success"

		else:
			redirect_url = "/payment-failed"

		if redirect_to and redirect_to != "no-redirection":
			redirect_url += "?" + urlencode({"redirect_to": redirect_to})
		if redirect_message:
			# @dokos: upstream fixed this in StripeSettings.finalize_request (frappe/payments#278);
			# in dokos, Stripe and the other gateways inherit this shared method instead.
			redirect_url += ("&" if "?" in redirect_url else "?") + urlencode(
				{"redirect_message": redirect_message}
			)

		return {"redirect_to": redirect_url, "status": self.integration_request.status}

	def change_integration_request_status(self, status, error_type, error):
		if hasattr(self, "integration_request"):
			self.flags.status_changed_to = status
			self.integration_request.db_set("status", status, update_modified=True)
			self.integration_request.db_set(error_type, error, update_modified=True)

		if hasattr(self, "update_reference_document_status"):
			self.update_reference_document_status(status)

	def get_or_create_payment_session(self, reference_doctype, reference_docname, reference=None):
		# Reuse the session already opened for this gateway reference, whatever its status: a retry
		# (webhook after return page, second return-page hit) must not open a new session, which would
		# be refused once the first one reached Success.
		if reference and (
			ps := frappe.db.get_value(
				"Payment Session",
				{
					"reference_doctype": reference_doctype,
					"reference_name": reference_docname,
					"payment_gateway_reference": cstr(reference),
				},
				order_by="creation desc",
			)
		):
			return frappe.get_doc("Payment Session", ps)

		return self.initiate_payment_session(
			reference_doctype=reference_doctype, reference_docname=reference_docname, reference=reference
		)

	def initiate_payment_session(self, reference_doctype, reference_docname, reference=None):
		return self.create_payment_session(reference_doctype, reference_docname, reference=reference)

	def create_payment_session(self, reference_doctype, reference_name, reference=None):
		reference_document = frappe.get_doc(reference_doctype, reference_name)

		payment_session = frappe.new_doc("Payment Session")
		payment_session.payment_gateway = reference_document.payment_gateway
		payment_session.reference_doctype = reference_doctype
		payment_session.reference_name = reference_name
		payment_session.payment_gateway_reference = reference
		payment_session.insert(ignore_permissions=True)

		return payment_session

	def update_payment_session(self, payment_request_doc, status, reference=None, payment=None):
		self.integration_request = self.get_or_create_payment_session(
			reference_doctype=payment_request_doc.doctype,
			reference_docname=payment_request_doc.name,
			reference=reference,
		)

		if payment:
			self.integration_request.db_set("data", str(payment))

		if status == "Pending":
			return

		elif status == "Failed":
			self.integration_request.db_set("status", "Failed")

		elif status == "Paid":
			self.integration_request.db_set("status", "Success")


def validate_integration_request(docname: str | None):
	if frappe.db.get_value("Integration Request", docname, "status") == "Cancelled":
		frappe.throw(_("Expired Token"))


def get_payment_gateway_controller(payment_gateway):
	"""Return payment gateway controller"""
	gateway = frappe.get_doc("Payment Gateway", payment_gateway)
	if gateway.gateway_controller is None:
		try:
			return frappe.get_doc(f"{payment_gateway} Settings")
		except Exception:
			frappe.throw(_("{0} Settings not found").format(payment_gateway))
	else:
		try:
			return frappe.get_doc(gateway.gateway_settings, gateway.gateway_controller)
		except Exception:
			frappe.throw(_("{0} Settings not found").format(payment_gateway))


def get_gateway_controller(doctype, docname):
	payment_gateway = frappe.db.get_value(doctype, docname, "payment_gateway")
	gateway_controller = frappe.db.get_value("Payment Gateway", payment_gateway, "gateway_controller")
	return gateway_controller


def is_v2_gateway(payment_gateway) -> bool:
	"""Return True if ``payment_gateway`` uses the v2 PaymentController flow.

	Data-driven and reversible: a gateway is v2 only when its ``gateway_settings`` doctype has a
	controller registered via the ``payment_v2_controllers`` hook. No gateway is registered yet, so
	this returns False everywhere and the v1 flow stays in effect. Rollout is gateway-by-gateway by
	adding a hook entry.
	"""
	if not payment_gateway:
		return False
	gateway_settings = frappe.get_cached_value("Payment Gateway", payment_gateway, "gateway_settings")
	if not gateway_settings:
		return False
	mapping = frappe.get_hooks("payment_v2_controllers") or {}
	return gateway_settings in mapping


# Guest checkout entry point — public by design.
@frappe.whitelist(allow_guest=True, xss_safe=True)  # nosemgrep
def get_checkout_url(**kwargs):
	try:
		if kwargs.get("payment_gateway"):
			doc = frappe.get_doc("{} Settings".format(kwargs.get("payment_gateway")))
			return doc.get_payment_url(**kwargs)
		else:
			raise Exception
	except Exception:
		frappe.respond_as_web_page(
			_("Something went wrong"),
			_(
				"Looks like something is wrong with this site's payment gateway configuration. No payment has been made."
			),
			indicator_color="red",
			http_status_code=frappe.ValidationError.http_status_code,
		)


def create_payment_gateway(gateway, settings=None, controller=None):
	# NOTE: we don't translate Payment Gateway name because it is an internal doctype
	if not frappe.db.exists("Payment Gateway", gateway):
		payment_gateway = frappe.get_doc(
			{
				"doctype": "Payment Gateway",
				"gateway": gateway,
				"gateway_settings": settings,
				"gateway_controller": controller,
			}
		)
		payment_gateway.insert(ignore_permissions=True)


def after_install():
	add_payment_gateway_account_child_columns()
	make_custom_fields()
	make_payments_erpnext_custom_fields()


def add_payment_gateway_account_child_columns():
	# an old ERPNext table has no child columns, and syncing a doctype doesn't add them to an existing table
	frappe.get_doc("DocType", "Payment Gateway Account").add_child_table_fields()
	frappe.db.updatedb("Payment Gateway Account")


def make_custom_fields():
	if not frappe.get_meta("Web Form").has_field("payments_tab"):
		click.secho("* Installing Payment Custom Fields in Web Form")

		create_custom_fields(
			{
				"Web Form": [
					{
						"fieldname": "payments_tab",
						"fieldtype": "Tab Break",
						"label": "Payments",
						"insert_after": "custom_css",
					},
					{
						"default": "0",
						"fieldname": "accept_payment",
						"fieldtype": "Check",
						"label": "Accept Payment",
						"insert_after": "payments",
					},
					{
						"depends_on": "accept_payment",
						"fieldname": "payment_gateway",
						"fieldtype": "Link",
						"label": "Payment Gateway",
						"options": "Payment Gateway",
						"insert_after": "accept_payment",
					},
					{
						"default": "Buy Now",
						"depends_on": "accept_payment",
						"fieldname": "payment_button_label",
						"fieldtype": "Data",
						"label": "Button Label",
						"insert_after": "payment_gateway",
					},
					{
						"depends_on": "accept_payment",
						"fieldname": "payment_button_help",
						"fieldtype": "Text",
						"label": "Button Help",
						"insert_after": "payment_button_label",
					},
					{
						"fieldname": "payments_cb",
						"fieldtype": "Column Break",
						"insert_after": "payment_button_help",
					},
					{
						"default": "0",
						"depends_on": "accept_payment",
						"fieldname": "amount_based_on_field",
						"fieldtype": "Check",
						"label": "Amount Based On Field",
						"insert_after": "payments_cb",
					},
					{
						"depends_on": "eval:doc.accept_payment && doc.amount_based_on_field",
						"fieldname": "amount_field",
						"fieldtype": "Select",
						"label": "Amount Field",
						"insert_after": "amount_based_on_field",
					},
					{
						"depends_on": "eval:doc.accept_payment && !doc.amount_based_on_field",
						"fieldname": "amount",
						"fieldtype": "Currency",
						"label": "Amount",
						"insert_after": "amount_field",
					},
					{
						"depends_on": "accept_payment",
						"fieldname": "currency",
						"fieldtype": "Link",
						"label": "Currency",
						"options": "Currency",
						"insert_after": "amount",
					},
				]
			}
		)
	except frappe.exceptions.Redirect:
		pass



def make_payments_erpnext_custom_fields():
	apps = frappe.get_installed_apps()
	if "erpnext" not in apps or "payments" not in apps:
		return

	custom_fields = get_payments_erpnext_custom_fields()

	for doctype, fields in custom_fields.items():
		click.secho(f"* Installing Payments Custom Fields in {doctype}")

		# these fields need both apps, and uninstalling an app deletes the fields tagged with its module
		module = "Payments" if doctype in ("Subscription Plan", "Payment Request") else "Accounts"
		for field in fields:
			field["module"] = module

	create_custom_fields(custom_fields)


def get_payments_erpnext_custom_fields():
	return {
		"GoCardless Mandate": [
			{
				"fieldname": "customer",
				"fieldtype": "Link",
				"in_list_view": 1,
				"label": "Customer",
				"options": "Customer",
				"reqd": 1,
				"insert_after": "disabled",
			}
		],
		"Payment Gateway Account": [
			{
				"fieldname": "company",
				"fieldtype": "Link",
				"in_list_view": 1,
				"label": "Company",
				"options": "Company",
				"reqd": 1,
				"insert_after": "section_break_1",
			},
			{
				"fieldname": "payment_account",
				"fieldtype": "Link",
				"in_list_view": 1,
				"label": "Payment Account",
				"options": "Account",
				"reqd": 1,
				"insert_after": "company",
			},
		],
		"Payment Gateway": [
			{
				"fieldname": "pga_section",
				"fieldtype": "Section Break",
				"insert_after": "gateway_controller",
			},
			{
				"fieldname": "payment_gateway_account",
				"fieldtype": "Table",
				"label": "Payment Gateway Account",
				"options": "Payment Gateway Account",
				"insert_after": "pga_section",
			},
		],
		"Subscription Plan": [
			{
				"fieldname": "payment_gateway",
				"fieldtype": "Link",
				"label": "Payment Gateway",
				"options": "Payment Gateway",
				"insert_after": "column_break_16",
			},
			{
				"fieldname": "payment_account",
				"fieldtype": "Link",
				"label": "Payment Account",
				"options": "Account",
				"insert_after": "payment_gateway",
			},
		],
		"Payment Request": [
			{
				"fieldname": "payment_details_section",
				"fieldtype": "Section Break",
				"label": "Payment Gateway Details",
				"collapsible": 1,
				"collapsible_depends_on": "doc.payment_gateway",
				"depends_on": "eval: doc.payment_request_type == 'Inward'",
				"insert_after": "mute_email",
			},
			{
				"fieldname": "payment_gateway",
				"fieldtype": "Link",
				"label": "Payment Gateway",
				"options": "Payment Gateway",
				"insert_after": "payment_details_section",
			},
			{
				"fieldname": "payment_account",
				"fieldtype": "Link",
				"label": "Payment Account",
				"options": "Account",
				"mandatory_depends_on": "eval: doc.payment_gateway",
				"insert_after": "payment_gateway",
			},
			{
				"fieldname": "payment_channel",
				"fieldtype": "Select",
				"label": "Payment Channel",
				"options": "\nEmail\nPhone\nOther",
				"depends_on": 'eval: doc.payment_channel=="Phone"',
				"read_only": 1,
				"insert_after": "payment_account",
			},
			{
				"fieldname": "column_break_pnyv",
				"fieldtype": "Column Break",
				"insert_after": "payment_channel",
			},
			{
				"fieldname": "payment_url",
				"fieldtype": "Data",
				"label": "Payment URL",
				"length": 500,
				"options": "URL",
				"read_only": 1,
				"insert_after": "column_break_pnyv",
			},
			{
				"fieldname": "column_break_iiuv",
				"fieldtype": "Column Break",
				"insert_after": "payment_url",
			},
			{
				"fieldname": "phone_number",
				"fieldtype": "Data",
				"label": "Phone Number",
				"insert_after": "column_break_iiuv",
			},
		],
	}


def delete_custom_fields():
	if not frappe.get_meta("Web Form").has_field("payments_tab"):
		return

	click.secho("* Uninstalling Payment Custom Fields from Web Form")
	frappe.db.delete(
		"Custom Field",
		{
			"dt": "Web Form",
			"fieldname": (
				"in",
				(
					"payments_tab",
					"accept_payment",
					"payment_gateway",
					"payment_button_label",
					"payment_button_help",
					"payments_cb",
					"amount_field",
					"amount_based_on_field",
					"amount",
					"currency",
				),
			),
		},
	)

	frappe.clear_cache(doctype="Web Form")


def before_install():
	# TODO: remove this
	# This is done for erpnext CI patch test
	#
	# Since we follow a flow like install v14 -> restore v10 site
	# -> migrate to v12, v13 and then v14 again
	#
	# This app fails installing when the site is restored to v10 as
	# a lot of apis don;t exist in v10 and this is a (at the moment) required app for erpnext.
	if not frappe.get_meta("Module Def").has_field("custom"):
		return False


@contextmanager
def erpnext_app_import_guard():
	gitlab_link = '<a href="https://gitlab.com/dokos/dokos">Gitlab</a>'
	msg = _("Dokos app is not installed. Please install it from {0}").format(gitlab_link)
	try:
		yield
	except ImportError:
		frappe.throw(msg, title=_("Missing ERPNext App"))


def validate_erpnext_compatibility():
	if "erpnext" not in frappe.get_installed_apps():
		return

	# an older ERPNext still ships Payment Gateway Account
	# check the json, because the folder of a removed doctype can stay behind with its __pycache__
	doctype_json = frappe.get_app_path(
		"erpnext", "accounts", "doctype", "payment_gateway_account", "payment_gateway_account.json"
	)
	if os.path.exists(doctype_json):
		frappe.throw(_("Incompatible ERPNext app version detected. Please update the ERPNext app."))

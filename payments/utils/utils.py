from contextlib import contextmanager
from typing import TYPE_CHECKING
from urllib.parse import urlencode

import click
import frappe
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.model.document import Document
from frappe.utils import add_days, flt, nowdate

if TYPE_CHECKING:
	from erpnext.selling.doctype.payment_gateways_references.payment_gateways_references import (
		PaymentGatewaysReferences,
	)


class PaymentGatewayController(Document):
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
			# @dokos: upstream fixed this in StripeSettings.finalize_request (frappe/payments#284);
			# in dokos, Stripe and the other gateways inherit this shared method instead.
			redirect_url += ("&" if "?" in redirect_url else "?") + urlencode({"redirect_to": redirect_to})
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

	def get_or_create_payment_session(
		self, reference_doctype, reference_docname, reference=None, reuse_successful_session=False
	):
		if reuse_successful_session:
			# A payment already marked as successful can be processed again (e.g. if booking it failed):
			# creating a new session would be refused, so the existing one is reused.
			if ps := frappe.db.get_value(
				"Payment Session",
				{
					"status": "Success",
					"reference_doctype": reference_doctype,
					"reference_name": reference_docname,
				},
			):
				return frappe.get_doc("Payment Session", ps)

		query_filters = {
			"status": "Pending",
			"reference_doctype": reference_doctype,
			"reference_name": reference_docname,
		}

		if reference:
			query_filters["payment_gateway_reference"] = reference

		if ps := frappe.db.get_value("Payment Session", query_filters):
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
			reuse_successful_session=True,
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


@frappe.whitelist(allow_guest=True, xss_safe=True)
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


def can_make_immediate_payment(payment_request, controller):
	from payments.payment_gateways.doctype.stripe_settings.api.customer import StripeCustomer

	if frappe.get_cached_value("Payment Gateway", payment_request.payment_gateway, "disabled"):
		return

	customer = payment_request.get_customer()
	if not customer:
		return

	customer_doc = frappe.get_cached_doc("Customer", customer)
	payment_gateway_references = customer_doc.get(
		"payment_gateways_references", dict(payment_gateway=payment_request.payment_gateway), limit=1
	)
	if payment_request.payment_gateway and payment_gateway_references:
		reference: PaymentGatewaysReferences = payment_gateway_references[0]

		if controller.doctype == "Stripe Settings":
			if reference.customer_id:
				stripe_customer = StripeCustomer(controller).get(reference.customer_id)
				has_default_source = bool(stripe_customer.get("default_source"))
				has_default_payment_method = bool(
					stripe_customer.get("invoice_settings", {}).get("default_payment_method")
				)
				return has_default_source or has_default_payment_method

		elif controller.doctype == "GoCardless Settings":
			return bool(controller.check_mandate_validity(payment_request.get_customer()))

		elif controller.doctype == "Stancer Settings":
			if reference.customer_id and reference.payment_method_id:
				return True

		else:
			return bool(reference.payment_method_id)


def get_customer_from_integration_id(payment_gateway, customer_id):
	return frappe.db.get_value(
		"Payment Gateways References",
		dict(parenttype="Customer", payment_gateway=payment_gateway, customer_id=customer_id),
		"parent",
	)


@frappe.whitelist()
def update_payment_request_status(payment_request):
	payment_request_doc = frappe.get_doc("Payment Request", payment_request)
	gateway_controller = get_payment_gateway_controller(payment_request_doc.payment_gateway)
	try:
		gateway_controller.run_method(
			"on_payment_success", payment_request_doctype="Payment Request", payment_request=payment_request
		)
	except frappe.exceptions.Redirect:
		pass


def update_payment_requests_statuses():
	gateways_with_on_payment_success_method = ["Stancer Settings", "HelloAsso Settings", "Sumup Settings"]
	payment_gateways = frappe.get_all(
		"Payment Gateway",
		filters={"disabled": 0, "gateway_settings": ("in", gateways_with_on_payment_success_method)},
		pluck="name",
	)
	pending_statuses = ["Requested", "Pending", "Failed"]
	for pr in frappe.get_all(
		"Payment Request",
		filters={
			"status": ("in", pending_statuses),
			"payment_gateway": ("in", payment_gateways),
			"creation": (">=", add_days(nowdate(), -7)),
			"transaction_reference": ("is", "set"),
		},
	):
		update_payment_request_status(pr.name)


def gateways_supporting_immediate_payment() -> list[str]:
	"""Enabled Payment Gateways whose settings controller can charge a stored payment method.

	Derived from the controller classes rather than hard-coded, so a new gateway that implements
	``immediate_payment_processing`` is covered without touching this list.
	"""
	from frappe.model.base_document import get_controller

	gateways = []
	for gateway in frappe.get_all(
		"Payment Gateway", filters={"disabled": 0}, fields=["name", "gateway_settings"]
	):
		if not gateway.gateway_settings:
			continue
		try:
			controller = get_controller(gateway.gateway_settings)
		except Exception:
			continue
		if hasattr(controller, "immediate_payment_processing"):
			gateways.append(gateway.name)

	return gateways


def alert_on_stale_immediate_payments():
	"""Surface automatic payments that were never actually triggered.

	When an off-session charge fails, the gateway controller logs the error and returns nothing;
	the Payment Request simply stays ``Requested`` with no ``transaction_reference``, and callers
	such as the Subscription scheduler swallow the resulting exception into an Error Log. Nothing
	retries, and nothing tells anyone — a GoCardless type error once went unnoticed for five months
	and 60 uncollected direct debits. This turns that silence into a daily alert.
	"""
	gateways = gateways_supporting_immediate_payment()
	if not gateways:
		return

	stale = frappe.get_all(
		"Payment Request",
		filters={
			"docstatus": 1,
			"status": "Requested",
			"payment_gateway": ("in", gateways),
			"transaction_reference": ("is", "not set"),
			# Below two days a charge may legitimately still be in flight; beyond thirty there is
			# nothing actionable left, and re-alerting forever would only train people to ignore it.
			"creation": ("between", [add_days(nowdate(), -30), add_days(nowdate(), -2)]),
		},
		fields=["name", "party", "grand_total", "currency", "payment_gateway"],
		order_by="creation asc",
	)
	if not stale:
		return

	total = sum(flt(pr.grand_total) for pr in stale)
	parties = sorted({pr.party for pr in stale if pr.party})
	title = _("{0} automatic payments were never triggered").format(len(stale))
	details = _("Total {0} across {1} customers: {2}").format(
		frappe.utils.fmt_money(total, currency=stale[0].currency), len(parties), ", ".join(parties)
	)

	frappe.log_error(title=title, message=f"{details}\n\n" + "\n".join(pr.name for pr in stale))

	from frappe.desk.doctype.notification_log.notification_log import enqueue_create_notification
	from frappe.utils.user import get_users_with_role

	users = get_users_with_role("Accounts Manager")
	if not users:
		return

	enqueue_create_notification(
		users,
		{
			"type": "Alert",
			"subject": f"{title}. {details}",
			"document_type": "Payment Request",
			"document_name": stale[0].name,
			"from_user": frappe.session.user,
		},
		# One alert per batch per day: the job is daily, and the oldest stale request is a stable key.
		dedupe_on=["subject"],
	)


def after_migrate():
	make_custom_fields()


def make_custom_fields():
	click.secho("* Updating Payment Custom Fields in Web Form")
	create_custom_fields(get_custom_fields())
	frappe.clear_cache(doctype="Web Form")


def get_custom_fields():
	# For translations
	__ = _("Payments")
	__ = _("Accept Payment")
	__ = _("Payment Gateway")
	__ = _("Payment Type")
	__ = _("Amount Based On Field")
	__ = _("Amount Field")
	__ = _("Amount")
	__ = _("Currency Based On Field")
	__ = _("Currency Field")
	__ = _("Currency")
	__ = _("Button Label")
	__ = _("Button Help")

	return {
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
				"insert_after": "payments_tab",
			},
			# Payment options section
			{
				"depends_on": "accept_payment",
				"fieldname": "payments_sb01",
				"fieldtype": "Section Break",
				"insert_after": "accept_payment",
			},
			{
				"fieldname": "payment_gateway",
				"fieldtype": "Link",
				"label": "Payment Gateway",
				"options": "Payment Gateway",
				"insert_after": "payments_sb01",
			},
			{"fieldname": "payments_cb01", "fieldtype": "Column Break", "insert_after": "payment_gateway"},
			{
				"default": "Immediate payment",
				"fieldname": "payment_type",
				"fieldtype": "Select",
				"label": "Payment Type",
				"options": "Immediate payment\nAutomatic payments\nInitial payment followed by automatic payments",
				"insert_after": "payments_cb01",
				"translatable": "0",
			},
			# Amount and currency section
			{
				"depends_on": "eval:doc.accept_payment && (typeof doc.payment_type !== 'string' || doc.payment_type.match(/immediate|initial/i))",
				"fieldname": "payments_amount_section",
				"fieldtype": "Section Break",
				"insert_after": "payment_type",
			},
			{
				"default": "0",
				"fieldname": "amount_based_on_field",
				"fieldtype": "Check",
				"label": "Amount Based On Field",
				"insert_after": "payments_amount_section",
			},
			{
				"depends_on": "eval:doc.amount_based_on_field",
				"fieldname": "amount_field",
				"fieldtype": "Select",
				"label": "Amount Field",
				"insert_after": "amount_based_on_field",
				"translatable": "0",
			},
			{
				"depends_on": "eval:!doc.amount_based_on_field",
				"fieldname": "amount",
				"fieldtype": "Currency",
				"label": "Amount",
				"insert_after": "amount_field",
				"translatable": "0",
			},
			{"fieldname": "payments_cb02", "fieldtype": "Column Break", "insert_after": "amount"},
			{
				"default": "0",
				"fieldname": "currency_based_on_field",
				"fieldtype": "Check",
				"label": "Currency Based On Field",
				"insert_after": "payments_cb02",
			},
			{
				"depends_on": "eval:doc.currency_based_on_field",
				"fieldname": "currency_field",
				"fieldtype": "Select",
				"label": "Currency Field",
				"insert_after": "currency_based_on_field",
				"translatable": "0",
			},
			{
				"depends_on": "eval:!doc.currency_based_on_field",
				"fieldname": "currency",
				"fieldtype": "Link",
				"label": "Currency",
				"options": "Currency",
				"insert_after": "currency_field",
				"translatable": "0",
			},
			# Misc section
			{
				"fieldname": "payments_misc_section",
				"fieldtype": "Section Break",
				"insert_after": "currency",
			},
			{
				"default": "Pay now",
				"depends_on": "accept_payment",
				"fieldname": "payment_button_label",
				"fieldtype": "Data",
				"label": "Button Label",
				"insert_after": "payment_gateway",
				"translatable": "1",
			},
			{
				"depends_on": "accept_payment",
				"fieldname": "payment_button_help",
				"fieldtype": "Text",
				"label": "Button Help",
				"insert_after": "payment_button_label",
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
		frappe.throw(msg, title=_("Missing Dokos App"))


def safe_redirect_url(url: str | None) -> str:
	r"""Return ``url`` only if it points back into this site; otherwise ``/``.

	The payment result pages take their "Continue" link straight from a query parameter, and they are
	reachable by guests. That let an attacker hand a payer a crafted link:

	- ``?redirect_to=javascript:...`` — the scheme lands verbatim in ``href`` and runs, in this site's
	  origin, the moment the payer clicks Continue.
	- ``?redirect_to=https://evil.tld`` — an open redirect *from a payment confirmation page*, which is
	  about the most credible phishing hop there is. On payment-success it fires on a timer, with no
	  click at all.

	Jinja's autoescaping does not help: it stops an attacker breaking *out* of the attribute, but
	``javascript:alert(1)`` contains nothing that needs escaping.

	So only a site-relative path is allowed. ``//host`` (protocol-relative) and ``/\host`` (which some
	browsers also treat as protocol-relative) are rejected along with every absolute URL and scheme.
	"""
	if not url:
		return "/"

	# Strip control characters and whitespace first: "\njavascript:..." would otherwise slip past a
	# naive scheme check, and browsers ignore leading control chars in a URL.
	cleaned = "".join(c for c in str(url) if c not in "\t\r\n").strip()

	if not cleaned.startswith("/"):
		return "/"
	if cleaned.startswith(("//", "/\\", "/%2f", "/%5c")) or cleaned[:2].lower() in ("/\\",):
		return "/"

	return cleaned

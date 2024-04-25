# Copyright (c) 2019, Frappe Technologies Pvt. Ltd. and Contributors
# MIT License. See license.txt

import frappe
import frappe.www.list
from frappe import _
from frappe.www.me import get_context as get_frappe_context

from payments.payment_gateways.doctype.stripe_settings.api import StripePaymentMethod
from payments.templates.pages.stripe_checkout import get_api_key

from erpnext.controllers.website_list_for_contact import get_customers_suppliers
from erpnext.venue.doctype.booking_credit.booking_credit import get_balance

no_cache = 1


def get_context(context):
	if frappe.session.user == "Guest":
		frappe.throw(_("You need to be logged in to access this page"), frappe.PermissionError)

	get_frappe_context(context)

	context.enable_stripe = False
	context.enable_gocardless = False
	context.lang = frappe.local.lang
	context.credits_balance = {}

	active_tokens = frappe.get_all(
		"OAuth Bearer Token",
		filters=[["user", "=", frappe.session.user]],
		fields=["client"],
		distinct=True,
		order_by="creation",
	)
	context.third_party_apps = True if active_tokens else False

	customers, suppliers = get_customers_suppliers("Customer", frappe.session.user)
	if customers:
		customer = frappe.get_cached_doc("Customer", customers[0])
		payment_gateways = frappe.get_all(
			"Payment Gateway", filters={"gateway_settings": "Stripe Settings", "disabled": 0}, pluck="name"
		)
		if stripe_references := customer.get(
			"payment_gateways_references", dict(payment_gateway=("in", payment_gateways))
		):
			gateway_controller = frappe.db.get_value(
				"Payment Gateway", stripe_references[0].payment_gateway, "gateway_controller"
			)
			context.enable_stripe = True
			context.stripe_payment_methods = get_customer_payment_methods(
				stripe_references, customer.name, gateway_controller
			)
			context.publishable_key = get_api_key(gateway_controller)

		context.credits_balance = get_balance(customer.name)


def get_customer_payment_methods(controller, customer, stripe_customer_id):
	try:
		stripe_settings = frappe.get_doc("Stripe Settings", controller)
		return StripePaymentMethod(stripe_settings).get_list(stripe_customer_id)
	except Exception:
		frappe.log_error(
			_("[Portal] Stripe payment methods retrieval error for {0}").format(customer),
		)


@frappe.whitelist()
def remove_payment_card(id):
	try:
		customers, suppliers = get_customers_suppliers("Customer", frappe.session.user)
		if customers:
			customer = frappe.get_cached_doc("Customer", customers[0])
			payment_gateways = frappe.get_all(
				"Payment Gateway", filters={"gateway_settings": "Stripe Settings", "disabled": 0}, pluck="name"
			)
			if stripe_references := customer.get(
				"payment_gateways_references", dict(payment_gateway=("in", payment_gateways))
			):
				gateway_controller = frappe.db.get_value(
					"Payment Gateway", stripe_references[0].payment_gateway, "gateway_controller"
				)
				stripe_settings = frappe.get_doc("Stripe Settings", gateway_controller)
				return StripePaymentMethod(stripe_settings).detach(id)

	except Exception:
		frappe.log_error(_("[Portal] Stripe payment source deletion error"))


@frappe.whitelist()
def add_new_payment_card(payment_method):
	try:
		customers, suppliers = get_customers_suppliers("Customer", frappe.session.user)
		if customers:
			customer = frappe.get_cached_doc("Customer", customers[0])
			payment_gateways = frappe.get_all(
				"Payment Gateway", filters={"gateway_settings": "Stripe Settings", "disabled": 0}, pluck="name"
			)
			if stripe_references := customer.get(
				"payment_gateways_references", dict(payment_gateway=("in", payment_gateways))
			):
				gateway_controller = frappe.db.get_value(
					"Payment Gateway", stripe_references[0].payment_gateway, "gateway_controller"
				)
				stripe_settings = frappe.get_doc("Stripe Settings", gateway_controller)
				return StripePaymentMethod(stripe_settings).attach(
					payment_method, stripe_references[0].customer_id
				)

	except Exception:
		frappe.log_error(_("[Portal] New stripe payment source registration error"))

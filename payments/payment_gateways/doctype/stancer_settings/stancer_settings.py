# Copyright (c) 2024, Frappe Technologies and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.utils import call_hook_method, cint, get_url

from payments.utils.utils import PaymentGatewayController, get_payment_gateway_controller
from payments.utils import create_payment_gateway

from payments.payment_gateways.doctype.stancer_settings.api import (
	StancerCustomer,
	StancerCustomersAPI,
	StancerPaymentIntentsAPI,
	StancerPaymentIntent,
	StancerWebhook,
	StancerWebhooksAPI,
	StancerPaymentsAPI
)

WEBHOOK_ENDPOINT = "/api/method/payments.payment_gateways.doctype.stancer_settings.webhooks?account="

PAYMENT_STATUSES = {
	"pending": ["authorized", "capture_sent", "available", "requested", "attempted"],
	"success": ["to_capture", "captured", "success"],
	"failure": ["disputed", "expired", "failed", "refused", "declined", "unavailable"],
}

class StancerSettings(PaymentGatewayController):
	currency_wise_minimum_charge_amount = {
		"EUR": 0.50,
	}

	def get_secret_key(self):
		return self.get_password("private_key", raise_exception=False)

	def get_public_key(self):
		return self.public_key

	def validate_transaction_currency(self, currency):
		if currency not in ["EUR", "USD", "GBP", "CAD", "AUD", "CHF", "DKK", "NOK", "PLN", "SEK"]:
			frappe.throw(
				_(
					"Please select another payment method. Stancer does not support transactions in currency '{0}'"
				).format(currency)
			)

	def on_update(self):
		create_payment_gateway(
			"Stancer-" + self.gateway_name, settings="Stancer Settings", controller=self.gateway_name
		)
		call_hook_method("payment_gateway_enabled", gateway="Stancer-" + self.gateway_name)

	def get_payment_url(self, **kwargs):
		data = kwargs

		payment_intent = self.create_payment(**data)

		if payment_intent and payment_intent.get("url"):
			return f"{payment_intent.get('url')}?lang=fr"
		else:
			return get_url("payment-failed")

	def create_payment(self, **kwargs):
		data = kwargs

		api = StancerPaymentIntentsAPI(self)

		payment_intent = StancerPaymentIntent(
			description = data.get("description") or data.get("title"),
			amount = cint(data.get("amount")) * 100,
			currency = data.get("currency").lower(),
			order_id = data.get("order_id"),
			return_url = get_url(f"payment-success?payment_key={data.get('payment_key')}" if data.get("payment_key") else "payment-success"),
			methods_allowed=["card", "sepa"]
		)

		stancer_payment_intent = api.create(data=dict(**payment_intent))

		if data.get("reference_doctype") == "Payment Request":
			frappe.db.set_value(data["reference_doctype"], data["reference_docname"], "transaction_reference", stancer_payment_intent.get("id"))

		return stancer_payment_intent

	def on_payment_success(self, payment_request: str):
		payment_request_doc = frappe.get_doc("Payment Request", payment_request)
		payment_intents_api = StancerPaymentIntentsAPI(self)

		payments = []
		if payment_request_doc.transaction_reference:
			payments = payment_intents_api.get_payments(payment_request_doc.transaction_reference)

		if not payments.get("payments"):
			payments_api = StancerPaymentsAPI(self)
			payments = payments_api.get_list(dict(order_id=payment_request))

		status = "Pending"
		reference_no = None
		if payments.get("payments"):
			if any(payment.get("status") for payment in payments.get("payments") if payment.get("status") in PAYMENT_STATUSES["success"]):
				status = "Paid"
			elif any(payment.get("status") for payment in payments.get("payments") if payment.get("status") in PAYMENT_STATUSES["failure"]):
				status = "Failed"

			reference_no = payments.get("payments")[0].get("id")

		payment_request_doc.run_method("on_payment_authorized", status=status, reference_no=reference_no)


@frappe.whitelist()
def update_payment_request_status(payment_request):
	payment_request_doc = frappe.get_doc("Payment Request", payment_request)
	gateway_controller = get_payment_gateway_controller(payment_request_doc.payment_gateway)
	gateway_controller.run_method("on_payment_success", payment_request=payment_request)


@frappe.whitelist()
def create_delete_webhooks(settings, action="create"):
	stancer_settings = frappe.get_doc("Stancer Settings", settings)
	url = f"{frappe.utils.get_url(WEBHOOK_ENDPOINT)}{stancer_settings.name}"

	if action == "create":
		return create_webhooks(stancer_settings, url)
	elif action == "delete":
		return delete_webhooks(stancer_settings, url)


def create_webhooks(stancer_settings, url):
	try:
		webhooks_api = StancerWebhooksAPI(stancer_settings)
		webhook = StancerWebhook(url=url)
		result = webhooks_api.create(data=dict(**webhook))
		if result:
			frappe.db.set_value(
				"Stancer Settings", stancer_settings.name, "webhook_secret_key", result.get("secret")
			)
		return result
	except Exception:
		frappe.log_error(_("Stancer webhook creation error"))


def delete_webhooks(stancer_settings, url):
	webhooks_api = StancerWebhooksAPI(stancer_settings)
	webhooks_list = webhooks_api.get_list()

	for webhook in webhooks_list.get("webhook_endpoints", []):
		if webhook.get("url") == url:
			try:
				webhooks_api.delete(webhook.get("id"))
				frappe.db.set_value("Stancer Settings", stancer_settings.name, "webhook_secret_key", "")
			except Exception:
				frappe.log_error(_("Stancer webhook deletion error"))

	return webhooks_list

@frappe.whitelist()
def get_webhooks(settings):
	stancer_settings = frappe.get_doc("Stancer Settings", settings)
	webhooks_api = StancerWebhooksAPI(stancer_settings)
	return webhooks_api.get_list()


def handle_webhooks(**kwargs):
	integration_request = frappe.get_doc(kwargs.get("doctype"), kwargs.get("docname"))
	integration_request.handle_failure(
		{"message": _("This type of event is not handled")}, "Not Handled"
	)
# Copyright (c) 2024, Frappe Technologies and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.utils import call_hook_method, cint, get_url

from payments.utils.utils import PaymentGatewayController
from payments.utils import create_payment_gateway

from payments.payment_gateways.doctype.stancer_settings.api import (StancerCustomer, StancerCustomersAPI, StancerPaymentIntentsAPI, StancerPaymentIntent)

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
			return_url = get_url("payment-success"),
			methods_allowed=["card", "sepa"]
		)

		return api.create(data=dict(**payment_intent))

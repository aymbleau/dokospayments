# Copyright (c) 2024, Frappe Technologies and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.utils import call_hook_method, cint

from payments.utils.utils import PaymentGatewayController
from payments.utils import create_payment_gateway

import stancer

class StancerSettings(PaymentGatewayController):
	@property
	def stancer(self):
		"""stancer is moved to property because it would be pickled by frappe.get_cached_doc"""
		return stancer

	def get_secret_key(self):
		return self.get_password("private_key", raise_exception=False)

	def get_public_key(self):
		return self.public_key

	def configure_stancer(self):
		self.stancer_conf = self.stancer.Config()
		self.stancer_conf.mode = "test"
		self.stancer_conf.keys = (self.get_secret_key(), self.get_public_key())

	def validate_transaction_currency(self, currency):
		if currency not in ["EUR", "USD", "GBP", "CAD", "AUD"]:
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

		payment = self.create_payment(**data)

		return f"https://payment.stancer.com/{self.get_public_key()}/{payment.id}?lang=fr"

	def create_payment(self, **kwargs):
		self.configure_stancer()

		data = kwargs


		auth = self.stancer.Auth()

		payment = self.stancer.Payment()

		payment.description = data.get("description") or data.get("title")
		payment.amount = cint(data.get("amount")) * 100
		payment.currency = data.get("currency") or "EUR"
		payment.order_id = data.get("order_id")
		payment.unique_id = data.get("order_id")
		payment.auth = auth
		payment.return_url = "https://dokos.io"

		return payment.send()
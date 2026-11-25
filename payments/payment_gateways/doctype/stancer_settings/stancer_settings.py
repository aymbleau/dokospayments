# Copyright (c) 2024, Frappe Technologies and contributors
# For license information, please see license.txt

from typing import TYPE_CHECKING
from urllib.parse import quote_plus

import frappe
from frappe import _
from frappe.contacts.doctype.address.address import get_default_address
from frappe.contacts.doctype.contact.contact import get_default_contact
from frappe.utils import call_hook_method, flt, get_url

from payments.payment_gateways.doctype.stancer_settings.api import (
	StancerCustomer,
	StancerCustomersAPI,
	StancerDisputesAPI,
	StancerPayment,
	StancerPaymentIntent,
	StancerPaymentIntentsAPI,
	StancerPaymentsAPI,
	StancerPayoutsAPI,
	StancerRefunds,
	StancerRefundsAPI,
	StancerWebhook,
	StancerWebhooksAPI,
)
from payments.utils import create_payment_gateway
from payments.utils.utils import PaymentGatewayController

if TYPE_CHECKING:
	from erpnext.accounts.doctype.mode_of_payment_account.mode_of_payment_account import ModeofPaymentAccount
	from erpnext.accounts.doctype.payment_entry.payment_entry import PaymentEntry

# v2 webhook ingress (payments.webhooks.handle): StancerController verifies the Stancer-Signature header.
WEBHOOK_ENDPOINT = "/api/method/payments.webhooks.handle?gateway="
# Endpoint of the v1 integration. Webhooks registered on it are removed with the new ones.
LEGACY_WEBHOOK_ENDPOINT = "/api/method/payments.payment_gateways.doctype.stancer_settings.webhooks?account="

# Stancer only accepts these currencies on the payment / payment intent endpoints
STANCER_SUPPORTED_CURRENCIES = ("EUR", "USD", "GBP")

# Stancer field length limits (see https://docs.stancer.com)
STANCER_DESCRIPTION_MAX_LENGTH = 64
STANCER_DESCRIPTION_MIN_LENGTH = 3
STANCER_ORDER_ID_MAX_LENGTH = 36

PAYMENT_STATUSES = {
	"pending": ["authorized", "available", "requested", "attempted"],
	"success": ["capture_sent", "to_capture", "captured", "success"],
	"failure": ["disputed", "expired", "failed", "refused", "declined", "unavailable"],
}


def pick_processed_payment(payments: list) -> dict:
	"""The payment that says how an intent ended: a successful one if there is any, else the last.

	An intent accepts several methods and stays payable, so a customer can pay by SEPA and then try a
	card. The last attempt failing must not hide the one that took the money.
	"""
	if not payments:
		return {}
	for payment in payments:
		if payment.get("status") in PAYMENT_STATUSES["success"]:
			return payment
	return payments[-1]


def describe_stancer_failure(payment: dict) -> str:
	"""The reason Stancer gives for a failed payment, as text for the Payment Request."""
	if not payment:
		return _("Stancer has no payment for this request")

	reason = _("Stancer status: {0}").format(payment.get("status") or _("unknown"))
	if payment.get("response"):
		reason += " - " + _("response code {0}").format(payment.get("response"))
	return reason[:140]


class StancerSettings(PaymentGatewayController):
	currency_wise_minimum_charge_amount = {  # noqa: RUF012
		"EUR": 0.50,
	}

	def validate(self):
		if not self.get_payment_methods():
			frappe.throw(_("Please select at least one payment method"))

	def get_secret_key(self):
		return self.get_password("private_key", raise_exception=False)

	def get_public_key(self):
		return self.public_key

	def validate_transaction_currency(self, currency):
		if currency not in STANCER_SUPPORTED_CURRENCIES:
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

	def get_customers_api(self):
		return StancerCustomersAPI(self)

	def get_payment_intents_api(self):
		return StancerPaymentIntentsAPI(self)

	def get_payments_api(self):
		return StancerPaymentsAPI(self)

	def get_disputes_api(self):
		return StancerDisputesAPI(self)

	def get_refunds_api(self):
		return StancerRefundsAPI(self)

	def get_payouts_api(self):
		return StancerPayoutsAPI(self)

	def get_payment_disputes(self, payment_id):
		payments_api = self.get_payments_api()
		return payments_api.get_disputes(payment_id)

	def get_dispute(self, dispute_id):
		dispute_api = self.get_disputes_api()
		return dispute_api.get_one(dispute_id)

	def create_refund(self, payment_id, amount):
		if flt(amount) <= 0:
			frappe.throw(_("The refunded amount must be positive"))

		refund = StancerRefunds(payment=payment_id, amount=round(flt(amount) * 100))

		refunds_api = self.get_refunds_api()
		return refunds_api.create(data=dict(**refund))

	def payment_was_voided(self, payment_id) -> bool:
		"""Stancer cancels a payment it has not captured yet instead of refunding it."""
		return self.get_payments_api().get_one(payment_id).get("status") == "canceled"

	def get_payment_url(self, **kwargs):
		data = kwargs

		payment_intent = self.create_payment_intent(**data)

		if payment_intent and payment_intent.get("url"):
			return f"{payment_intent.get('url')}?lang=fr"
		else:
			return get_url("payment-failed")

	def get_payment_methods(self):
		payment_methods = []
		if self.card:
			payment_methods.append("card")
		if self.sepa:
			payment_methods.append("sepa")
		return payment_methods

	def get_customer_id(self, customer):
		if payment_gateway := frappe.db.get_value(
			"Payment Gateway",
			dict(gateway_settings="Stancer Settings", gateway_controller=self.name, disabled=0),
		):
			return frappe.db.get_value(
				"Payment Gateways References",
				dict(
					parenttype="Customer",
					parent=customer,
					payment_gateway=payment_gateway,
				),
				"customer_id",
			)

	def get_customer_references(self, customer, payment_gateway):
		customer = frappe.get_cached_doc("Customer", customer)
		if references := customer.get(
			"payment_gateways_references", dict(payment_gateway=payment_gateway), limit=1
		):
			return references[0]

		return {}

	def get_or_create_customer(self, payment_request_doctype, payment_request):
		payment_request_doc = frappe.get_doc(payment_request_doctype, payment_request)
		if not payment_request_doc.customer:
			return

		customer_doc = frappe.get_cached_doc("Customer", payment_request_doc.customer)
		customer_api = self.get_customers_api()

		if stancer_id := customer_doc.get(
			"payment_gateways_references", dict(payment_gateway=payment_request_doc.payment_gateway)
		):
			try:
				res = customer_api.get_one(stancer_id[0].customer_id)
				return res.get("id")
			except Exception:
				frappe.delete_doc(
					"Payment Gateways References", stancer_id[0].name, force=True, ignore_permissions=True
				)

		primary_contact = self.get_primary_contact(customer_doc) or frappe._dict()
		primary_address = self.get_primary_address(customer_doc) or frappe._dict()
		country_code = None
		if primary_address and primary_address.country:
			country_code = frappe.db.get_value("Country", primary_address.country, "code")

		customer_obj = StancerCustomer(
			name=customer_doc.customer_name,
			email=payment_request_doc.get("email_to")
			or payment_request_doc.get("email")
			or primary_contact.get("email_id"),
			mobile=parse_phone_number(primary_contact.mobile_no, country_code),
			legal_id=customer_doc.tax_id,
			country=country_code,
			external_id=customer_doc.name,
		)

		stancer_customer = customer_api.create(data=dict(**customer_obj))

		customer_doc.append(
			"payment_gateways_references",
			{
				"payment_gateway": payment_request_doc.payment_gateway,
				"customer_id": stancer_customer.get("id"),
			},
		)
		customer_doc.flags.ignore_permissions = True
		customer_doc.save()

		return stancer_customer.get("id")

	@staticmethod
	def get_primary_contact(customer):
		if customer.customer_primary_contact:
			contact = frappe.db.get_value("Contact", customer.customer_primary_contact, "name")
		else:
			contact = get_default_contact(customer.doctype, customer.name)

		if contact:
			return frappe.get_doc("Contact", contact)

	@staticmethod
	def get_primary_address(customer):
		if customer.customer_primary_address:
			address = frappe.db.get_value("Address", customer.customer_primary_address, "name")
		else:
			address = get_default_address(customer.doctype, customer.name)

		if address:
			return frappe.get_doc("Address", address)

	def create_payment_intent(self, **kwargs):
		data = kwargs

		try:
			if pi_id := self.get("transaction_reference"):
				pi = self.get_payment_intents_api().get_one(pi_id)
				if pi and pi.get("status") != "canceled":
					return pi
		except Exception:
			frappe.log_error()  # pass

		customer_id = data.get("customer_id") or self.get_or_create_customer(
			data.get("reference_doctype"), data.get("reference_docname")
		)

		default_return_url = f"payment-return?reference_doctype={quote_plus(data.get('reference_doctype'))}&reference_docname={quote_plus(data.get('reference_docname'))}"
		payment_intent_api = self.get_payment_intents_api()
		payment_intent = StancerPaymentIntent(
			description=sanitize_stancer_description(data.get("description") or data.get("title")),
			amount=round(flt(data.get("amount")) * 100),
			currency=validate_stancer_currency(data.get("currency")),
			order_id=sanitize_stancer_order_id(data.get("order_id")),
			return_url=validate_stancer_return_url(
				get_url(
					f"payment-return?payment_key={data.get('payment_key')}"
					if data.get("payment_key")
					else default_return_url
				)
			),
			methods_allowed=self.get_payment_methods(),
			customer=customer_id,
			card=data.get("card"),
			sepa=data.get("sepa"),
		)
		try:
			stancer_payment_intent = payment_intent_api.create(data=dict(**payment_intent))
		except Exception:
			log_stancer_request_error("payment intent")
			raise

		if frappe.db.has_column(data.get("reference_doctype"), "transaction_reference"):
			frappe.db.set_value(
				data["reference_doctype"],
				data["reference_docname"],
				"transaction_reference",
				stancer_payment_intent.get("id"),
			)

		# For compatibility with web forms
		if frappe.db.has_column(data.get("reference_doctype"), "reference_no"):
			frappe.db.set_value(
				data["reference_doctype"],
				data["reference_docname"],
				"reference_no",
				stancer_payment_intent.get("id"),
			)

		self.payment_session = self.get_or_create_payment_session(
			reference_doctype=data.get("reference_doctype"),
			reference_docname=data.get("reference_docname"),
			reference=stancer_payment_intent.get("id"),
		)
		self.payment_session.db_set("data", str(stancer_payment_intent))

		return stancer_payment_intent

	def create_payment(self, **kwargs):
		data = kwargs

		customer_id = data.get("customer_id") or self.get_or_create_customer(
			data.get("reference_doctype"), data.get("reference_docname")
		)

		default_return_url = f"payment-return?reference_doctype={quote_plus(data.get('reference_doctype'))}&reference_docname={quote_plus(data.get('reference_docname'))}"
		payment_api = self.get_payments_api()
		payment = StancerPayment(
			description=sanitize_stancer_description(data.get("description") or data.get("title")),
			amount=round(flt(data.get("amount")) * 100),
			currency=validate_stancer_currency(data.get("currency")),
			order_id=sanitize_stancer_order_id(data.get("order_id")),
			return_url=validate_stancer_return_url(
				get_url(
					f"payment-return?payment_key={data.get('payment_key')}"
					if data.get("payment_key")
					else default_return_url
				)
			),
			methods_allowed=self.get_payment_methods(),
			customer=customer_id,
			card=data.get("card"),
			sepa=data.get("sepa"),
			unique_id=data.get("unique_id"),
		)

		try:
			stancer_payment = payment_api.create(data=dict(**payment))
		except Exception:
			log_stancer_request_error("payment")
			raise

		return stancer_payment

	def on_payment_success(self, payment_request_doctype: str, payment_request: str):
		status = self.process_payment(payment_request_doctype, payment_request)
		frappe.local.flags.redirect_location = "payment-success" if status == "Paid" else "payment-failed"
		raise frappe.Redirect

	def process_payment(self, payment_request_doctype: str, payment_request: str) -> str:
		"""Resolve the gateway payment status for a Payment Request and drive on_payment_authorized.

		Shared by the browser return page (``on_payment_success``, which then redirects) and the
		webhook handler (which runs in the background and must not redirect). Returns the resolved
		status: "Paid", "Failed" or "Pending".
		"""
		payment_request_doc = frappe.get_doc(payment_request_doctype, payment_request)
		payment = {}
		if payment_request_doc.get("transaction_reference"):
			payment = self.get_processed_payment(payment_request_doc.transaction_reference)
		elif payment_request_doc.get("reference_no"):
			payment = self.get_processed_payment(payment_request_doc.reference_no)

		if not payment:
			payments_api = self.get_payments_api()
			if payments := payments_api.get_list(dict(order_id=payment_request)):
				if payments.get("payments"):
					payment = next(iter(payments.get("payments")))

		status = "Failed"
		reference_no = None
		if payment:
			status = "Pending"
			if payment.get("status") in PAYMENT_STATUSES["success"]:
				status = "Paid"
			elif payment.get("status") in PAYMENT_STATUSES["failure"]:
				status = "Failed"

			reference_no = payment.get("id")
			self.register_customer(payment_request_doc, payment)

		if not reference_no and payment_request_doc.get("transaction_reference"):
			reference_no = payment_request_doc.transaction_reference

		elif not reference_no and payment_request_doc.get("reference_no"):
			reference_no = payment_request_doc.reference_no

		if status == "Failed" and payment_request_doc.status != "Failed":
			# Before the status changes, so the "Payment Request Failed" notification can show it.
			payment_request_doc.db_set("failed_reason", describe_stancer_failure(payment))

		try:
			self.update_payment_session(payment_request_doc, status, reference_no, payment)
			payment_request_doc.run_method("on_payment_authorized", status=status, reference_no=reference_no)
			frappe.db.commit()  # To fix: Can currently be called from a GET method

		except Exception:
			payment_request_doc.log_error("Stancer payment entry creation error")
			frappe.db.commit()

		return status

	def get_intent_payments(self, ref: str) -> list:
		"""Every payment made on a payment intent, oldest first."""
		payments = self.get_payment_intents_api().get_payments(ref) or {}
		return list(payments.get("payments") or [])

	def get_processed_payment(self, ref: str):
		if not isinstance(ref, str):
			return {}

		if ref.startswith("pi_"):
			return pick_processed_payment(self.get_intent_payments(ref))
		else:
			payments_api = self.get_payments_api()
			if payment := payments_api.get_one(ref):
				return payment

		return {}

	def register_customer(self, payment_request, payment):
		from erpnext.accounts.doctype.payment_request.payment_request import get_mode_of_payment_for_company

		if payment.get("customer") and payment.get("customer", {}).get("id"):
			customer = payment_request.customer
			payment_gateway = frappe.db.get_value(
				"Payment Gateway",
				dict(gateway_settings="Stancer Settings", gateway_controller=self.name, disabled=0),
			)

			payment_methods = ["sepa", "card"]
			payment_method = payment_method_id = None
			for pm_name in payment_methods:
				if pm_info := payment.get(pm_name):
					payment_method = pm_name
					payment_method_id = pm_info.get("id")
					break

			existing_references = frappe.get_all(
				"Payment Gateways References",
				filters={
					"parenttype": "Customer",
					"parent": customer,
					"payment_gateway": payment_gateway,
				},
				fields=["customer_id", "payment_method", "payment_method_id", "name"],
			)

			for row in existing_references:
				if not (
					row.customer_id == payment.get("customer", {}).get("id")
					and row.payment_method == payment_method
					and row.payment_method_id == payment_method_id
				):
					frappe.db.set_value(
						"Payment Gateways References",
						row.name,
						"customer_id",
						payment.get("customer", {}).get("id"),
					)
					frappe.db.set_value(
						"Payment Gateways References", row.name, "payment_method", payment_method
					)
					frappe.db.set_value(
						"Payment Gateways References", row.name, "payment_method_id", payment_method_id
					)

			if not existing_references:
				new_reference = frappe.new_doc("Payment Gateways References")
				new_reference.parenttype = "Customer"
				new_reference.parent = customer
				new_reference.update(
					{
						"payment_gateway": payment_gateway,
						"customer_id": payment.get("customer", {}).get("id"),
						"payment_method": payment_method,
						"payment_method_id": payment_method_id,
					}
				)
				new_reference.insert(ignore_permissions=True)

			if not frappe.db.get_value("Customer", customer, "mode_of_payment"):
				mode_of_payment = get_mode_of_payment_for_company(payment_request.company, payment_gateway)
				frappe.db.set_value("Customer", customer, "mode_of_payment", mode_of_payment)

	def immediate_payment_processing(
		self, reference, customer, amount, currency, description, metadata, transaction_date=None
	):
		try:
			payment_request = frappe.get_doc("Payment Request", reference)
			customer_reference = self.get_customer_references(customer, payment_request.payment_gateway)
			customer_id = customer_reference.get("customer_id")
			payment = self.create_payment(
				**{
					"customer_id": customer_id,
					"description": description,
					"amount": amount,
					"currency": currency,
					"order_id": payment_request.name,
					"card": customer_reference.payment_method_id
					if customer_reference.payment_method == "card"
					else None,
					"sepa": customer_reference.payment_method_id
					if customer_reference.payment_method == "sepa"
					else None,
					"unique_id": payment_request.name,
					"reference_doctype": payment_request.doctype,
					"reference_docname": payment_request.name,
				}
			)

			return payment.get("id")
		except Exception:
			frappe.log_error(
				_("Stancer direct processing failed for {0}").format(reference),
				message=frappe.get_traceback(),
				reference_doctype=isinstance(metadata, dict) and metadata.get("reference_doctype"),
			)

	def get_transaction_fees(self, payment):
		payments_api = self.get_payments_api()
		stancer_payment = payments_api.get_one(payment)
		fee_amount = flt(stancer_payment.get("fee")) / 100.0
		vat_amount = (
			fee_amount * 0.2
		)  # TODO: Hardcoded VAT on fees until we can change it after receiving the payout
		return frappe._dict(
			base_amount=(flt(stancer_payment.get("amount")) / 100.0),
			fee_amount=fee_amount,
			tax_amount=vat_amount,
			exchange_rate=1,
		)

	def amend_payment_with_fees(self, docname: str) -> "PaymentEntry":
		doc: PaymentEntry = frappe.get_doc("Payment Entry", docname)  # type: ignore

		transaction_fees = self.get_transaction_fees(doc.reference_no)
		if not transaction_fees.base_amount or not transaction_fees.fee_amount:
			return doc

		if not doc.mode_of_payment:
			return doc

		if (
			doc.paid_amount == transaction_fees.base_amount
			and transaction_fees.fee_amount
			and doc.payment_request
		):
			mode_of_payment_defaults: ModeofPaymentAccount = frappe.db.get_value(
				"Mode of Payment Account",
				dict(parent=doc.mode_of_payment, company=doc.company),
				["default_account", "fee_account", "tax_account", "cost_center"],
				as_dict=True,
			)  # type: ignore
			amended_payment: PaymentEntry = frappe.copy_doc(doc, ignore_no_copy=False)  # type: ignore
			amended_payment.amended_from = doc.name
			amended_payment.paid_amount = transaction_fees.base_amount
			if transaction_fees.fee_amount:
				amended_payment.add_payment_gateway_fees(
					mode_of_payment_defaults.fee_account,
					mode_of_payment_defaults.cost_center,
					transaction_fees.fee_amount,
				)
			if transaction_fees.tax_amount:
				amended_payment.add_payment_gateway_taxes(
					mode_of_payment_defaults.tax_account,
					mode_of_payment_defaults.cost_center,
					transaction_fees.tax_amount,
				)
			fees = transaction_fees.fee_amount + transaction_fees.tax_amount
			amended_payment.deduct_fees_from_paid_amount(fees=fees)

			doc.cancel()

			amended_payment.insert()
			amended_payment.submit()

			doc = amended_payment

		return doc


def get_webhook_url(stancer_settings) -> str:
	"""Return the URL that Stancer must call for this account (v2 webhook ingress)."""
	return get_url(f"{WEBHOOK_ENDPOINT}{quote_plus('Stancer-' + stancer_settings.gateway_name)}")


def get_legacy_webhook_url(stancer_settings) -> str:
	return get_url(f"{LEGACY_WEBHOOK_ENDPOINT}{stancer_settings.name}")


def _get_settings_for_webhooks(settings):
	stancer_settings = frappe.get_doc("Stancer Settings", settings)
	# The webhook secret is a credential: only users who can edit the account may manage it.
	stancer_settings.check_permission("write")
	return stancer_settings


@frappe.whitelist()
def create_delete_webhooks(settings: str, action: str = "create"):
	stancer_settings = _get_settings_for_webhooks(settings)

	if action == "create":
		return create_webhooks(stancer_settings)
	elif action == "delete":
		return delete_webhooks(stancer_settings)


def create_webhooks(stancer_settings):
	"""Register the webhook endpoint on Stancer (POST /v2/webhooks/) and store its signing secret.

	If an endpoint with the same URL already exists, it is reused: Stancer returns its secret in the list.
	"""
	url = get_webhook_url(stancer_settings)
	try:
		webhooks_api = StancerWebhooksAPI(stancer_settings)
		existing = [
			webhook for webhook in webhooks_api.list_all("webhook_endpoints") if webhook.get("url") == url
		]
		result = existing[0] if existing else webhooks_api.create(data=dict(**StancerWebhook(url=url)))
		if result and result.get("secret"):
			stancer_settings.db_set("webhook_secret_key", result.get("secret"))
		return {"url": result.get("url"), "enabled": result.get("enabled")} if result else None
	except Exception:
		frappe.log_error(_("Stancer webhook creation error"))


def delete_webhooks(stancer_settings):
	"""Delete the endpoints of this account on Stancer: the v2 one and the v1 (legacy) one."""
	urls = (get_webhook_url(stancer_settings), get_legacy_webhook_url(stancer_settings))
	webhooks_api = StancerWebhooksAPI(stancer_settings)
	deleted = []

	for webhook in webhooks_api.list_all("webhook_endpoints"):
		if webhook.get("url") not in urls:
			continue
		try:
			webhooks_api.delete(webhook.get("id"))
			deleted.append(webhook.get("url"))
		except Exception:
			frappe.log_error(_("Stancer webhook deletion error"))

	if deleted:
		stancer_settings.db_set("webhook_secret_key", "")

	return {"deleted": deleted}


@frappe.whitelist()
def get_webhooks(settings: str):
	stancer_settings = _get_settings_for_webhooks(settings)
	webhooks_api = StancerWebhooksAPI(stancer_settings)
	# Never send the signing secrets to the browser.
	return {
		"webhook_url": get_webhook_url(stancer_settings),
		"webhook_endpoints": [
			{"url": webhook.get("url"), "enabled": webhook.get("enabled")}
			for webhook in webhooks_api.list_all("webhook_endpoints")
		],
	}


def handle_webhooks(**kwargs):
	integration_request = frappe.get_doc(kwargs.get("doctype"), kwargs.get("docname"))

	service_document = integration_request.get("service_document")
	service_id = integration_request.get("service_id")

	# Only payment / payment_intent events drive a Payment Request status update. Anything else
	# (customer, dispute, refund, ...) is acknowledged but not acted upon here.
	if service_document not in ("payment", "payment_intent") or not service_id:
		integration_request.handle_failure({"message": _("This type of event is not handled")}, "Not Handled")
		return

	event = frappe.parse_json(integration_request.get("data") or "{}")
	event_object = (event.get("data") or {}).get("object") or {}
	payment_request = find_payment_request_for_reference(service_id, event_object)

	if not payment_request:
		integration_request.handle_failure(
			{"message": _("No Payment Request found for reference {0}").format(service_id)}, "Not Handled"
		)
		return

	controller_name = integration_request.get("payment_gateway_controller")
	if controller_name:
		controller = frappe.get_doc("Stancer Settings", controller_name)
	else:
		from payments.utils import get_payment_gateway_controller

		gateway = frappe.db.get_value("Payment Request", payment_request, "payment_gateway")
		controller = get_payment_gateway_controller(gateway)

	try:
		controller.process_payment("Payment Request", payment_request)
		integration_request.handle_success({"message": "OK"})
	except Exception:
		integration_request.handle_failure({"message": frappe.get_traceback()}, "Failed")
		raise


def find_payment_request_for_reference(service_id, event_object=None):
	"""Resolve the Payment Request a Stancer payment/intent belongs to.

	Matches first on the reference stored on the Payment Request (``transaction_reference`` /
	``reference_no``), then falls back to the payment's ``order_id``, which Stancer sets to the
	Payment Request name.
	"""
	pr = frappe.db.get_value("Payment Request", {"transaction_reference": service_id})
	# reference_no is only present on Payment Request when a site adds it as a custom field
	# (web-form compatibility); guard the lookup so we don't query a missing column.
	if not pr and frappe.db.has_column("Payment Request", "reference_no"):
		pr = frappe.db.get_value("Payment Request", {"reference_no": service_id})
	if pr:
		return pr

	order_id = (event_object or {}).get("order_id")
	if order_id and frappe.db.exists("Payment Request", order_id):
		return order_id

	return None


def sanitize_stancer_description(description: str | None) -> str:
	"""Stancer requires a description between 3 and 64 characters."""
	description = (description or "").strip()
	if len(description) < STANCER_DESCRIPTION_MIN_LENGTH:
		description = _("Payment")
	return description[:STANCER_DESCRIPTION_MAX_LENGTH]


def sanitize_stancer_order_id(order_id: str | None) -> str | None:
	"""Stancer limits order_id to 36 characters."""
	if not order_id:
		return order_id
	return str(order_id)[:STANCER_ORDER_ID_MAX_LENGTH]


def validate_stancer_currency(currency: str | None) -> str:
	"""Stancer only accepts EUR, USD or GBP (lower-cased in the request body)."""
	if not currency or currency.upper() not in STANCER_SUPPORTED_CURRENCIES:
		frappe.throw(_("Stancer does not support transactions in currency '{0}'").format(currency))
	return currency.lower()


def validate_stancer_return_url(url: str) -> str:
	"""Stancer requires the return URL to be served over HTTPS."""
	if not url or not url.lower().startswith("https://"):
		frappe.throw(
			_(
				"Stancer requires the site to be served over HTTPS. The return URL '{0}' is not secure."
			).format(url)
		)
	return url


def log_stancer_request_error(context: str) -> None:
	"""Log the body of the last Stancer API response so 422s are self-diagnosing."""
	response = frappe.flags.integration_request
	details = ""
	if response is not None:
		try:
			details = response.text
		except Exception:
			details = ""

	frappe.log_error(
		title=_("Stancer {0} creation error").format(context),
		message=f"Stancer API response:\n{details}\n\n{frappe.get_traceback()}",
	)


def parse_phone_number(number: str, country_code: str):
	import phonenumbers

	try:
		if country_code:
			phonenumbers.parse(number, country_code.upper())
		else:
			phonenumbers.parse(number, None)
	except Exception:
		return None

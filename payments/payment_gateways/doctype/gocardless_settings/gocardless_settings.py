# Copyright (c) 2023, Dokos SAS and contributors
# For license information, please see license.txt


from urllib.parse import quote, urlencode

import frappe
import gocardless_pro
from frappe import _
from frappe.utils import call_hook_method, flt, get_url, getdate, nowdate
from gocardless_pro import errors

from payments._microcks import microcks_base_url, patch_gocardless_client
from payments.payment_gateways.doctype.gocardless_settings.api import (
	GoCardlessCustomers,
	GoCardlessMandates,
	GoCardlessPayments,
	GoCardlessPayoutItems,
	GoCardlessPayouts,
)
from payments.payment_gateways.doctype.gocardless_settings.webhook_events import (
	GoCardlessWebhookHandler,
)
from payments.utils import create_payment_gateway
from payments.utils.currency import to_minor_units
from payments.utils.utils import PaymentGatewayController


WEBHOOK_ENDPOINT = "/api/method/payments.payment_gateways.doctype.gocardless_settings.webhooks?account="


class GoCardlessSettings(PaymentGatewayController):
	supported_currencies = ["AUD", "CAD", "DKK", "EUR", "GBP", "NZD", "SEK", "USD"]  # noqa: RUF012

	@property
	def webhook_url(self):
		"""URL to register in GoCardless, so that its events reach this account."""
		if self.is_new():
			return None

		return get_url(WEBHOOK_ENDPOINT + quote(self.name, safe=""))

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		if not self.is_new():
			self.initialize_client()

	def validate(self):
		self.initialize_client()

	def initialize_client(self):
		self.environment = self.get_environment()
		try:
			self.client = gocardless_pro.Client(
				access_token=self.get_password(fieldname="access_token", raise_exception=False),
				environment=self.environment,
				# None outside the tests, in which case the SDK derives the URL from `environment`.
				base_url=microcks_base_url("GoCardless"),
			)
			patch_gocardless_client(self.client)
			return self.client
		except Exception as e:
			frappe.throw(str(e))

	def on_update(self):
		create_payment_gateway(
			"GoCardless-" + self.gateway_name, settings="GoCardless Settings", controller=self.gateway_name
		)
		call_hook_method("payment_gateway_enabled", gateway="GoCardless-" + self.gateway_name)

	def immediate_payment_processing(
		self,
		reference,
		customer,
		amount,
		currency,
		description,
		metadata,
		transaction_date=None,
	):
		try:
			# `transaction_date` reaches us as a `str` when the caller still holds the freshly built
			# Payment Request, and as a `datetime.date` once it has been reloaded from the database —
			# which is what the Subscription flow does. Normalise before comparing, or the `max()`
			# below raises a TypeError that only ever surfaced in an Error Log.
			charge_date = getdate(transaction_date) if transaction_date else getdate(nowdate())

			processed_data: dict = dict(
				amount=to_minor_units(amount, currency),
				currency=currency,
				description=description,
				reference=reference,
				links={},
				metadata=metadata,
				charge_date=charge_date.isoformat(),
			)

			valid = self.check_mandate_validity(customer)
			if valid:
				processed_data["links"] = {"mandate": valid.mandate}
				if valid.next_possible_charge_date:
					charge_date = max(charge_date, getdate(valid.next_possible_charge_date))
				# GoCardless expects an ISO date string, and `params` is JSON-serialised as-is.
				processed_data["charge_date"] = charge_date.isoformat()

				return getattr(GoCardlessPayments(self, reference).create(**processed_data), "id", None)
			else:
				frappe.throw(_("This customer has no valid mandate"))

		except frappe.ValidationError:
			raise
		except Exception:
			self.log_error(
				_(f"GoCardless direct processing failed for {reference}"),
			)

	class _MandateValidity:
		def __init__(self, mandate: str, next_possible_charge_date) -> None:
			self.mandate = mandate
			# As returned by the GoCardless API: an ISO date string, or None on a mandate that
			# cannot be charged yet. Never a `datetime.date` — normalise before comparing it
			# with any date coming from Frappe.
			self.next_possible_charge_date = next_possible_charge_date

	def check_mandate_validity(self, customer=None) -> _MandateValidity | None:
		if not frappe.db.has_table("Sepa Mandate"):
			return  # Payments must remain compatible with upstream ERPNext
		if customer and frappe.db.exists(
			"Sepa Mandate", dict(customer=customer, status=["not in", ["Cancelled", "Expired", "Failed"]])
		):
			registered_mandate: str = frappe.db.get_value(  # type: ignore
				"Sepa Mandate",
				dict(customer=customer, status=["not in", ["Cancelled", "Expired", "Failed"]]),
				"mandate",
			)
			if not registered_mandate:
				return

			try:
				mandate = GoCardlessMandates(self).get(registered_mandate)

				if (
					mandate.status == "pending_customer_approval"
					or mandate.status == "pending_submission"
					or mandate.status == "submitted"
					or mandate.status == "active"
				):
					return self._MandateValidity(registered_mandate, mandate.next_possible_charge_date)
			except errors.InvalidApiUsageError:
				pass
		return

	def get_environment(self):
		return "sandbox" if self.use_sandbox else "live"

	def validate_transaction_currency(self, currency):
		if currency not in self.supported_currencies:
			frappe.throw(
				_(
					"Please select another payment method. GoCardless does not support transactions in currency '{0}'"
				).format(currency)
			)

	def get_payment_url(self, **kwargs):
		return get_url(f"./integrations/gocardless_checkout?{urlencode(kwargs)}")

	def handle_redirect_flow(self, redirect_flow, reference_document):
		customer = reference_document.get("customer") or reference_document.get_customer()
		if not customer:
			frappe.throw(_("No customer found on reference document {0}").format(reference_document.name))

		GoCardlessMandates(self).register(redirect_flow.links.mandate, customer)

		GoCardlessCustomers(self).register(redirect_flow.links.customer, customer)

		amount = flt(reference_document.get("grand_total") or reference_document.get("amount"))
		if not amount:
			frappe.throw(_("Cannot determine payment amount from {0}").format(reference_document.name))

		currency = reference_document.get("currency")
		payment = GoCardlessPayments(self, reference_document.name).create(
			amount=to_minor_units(amount, currency),
			currency=currency,
			description=reference_document.get("subject") or reference_document.get("description"),
			reference=reference_document.name,
			links={"mandate": redirect_flow.links.mandate},
			metadata={
				"reference_doctype": reference_document.doctype,
				"reference_name": reference_document.name,
			},
		)

		return getattr(payment, "id", None)

	def get_transaction_fees(self, payments):
		if self.books_fees_at_payout():
			return self.no_transaction_fees()

		gc_payments = GoCardlessPayments(self).get(payments)
		gc_payment_links = getattr(gc_payments, "links", {})
		gc_payout = gc_payment_links.payout

		if not gc_payout:
			frappe.throw(_("This payment has not been paid out yet"))

		payout_items = GoCardlessPayoutItems(self).get_list(gc_payout)

		tax_amount = self.get_tax_amount(payout_items.records, gc_payments.id)
		fees = frappe._dict(
			base_amount=self.get_base_amount(payout_items.records, gc_payments.id),
			fee_amount=self.get_fee_amount(payout_items.records, gc_payments.id) - tax_amount,
			tax_amount=tax_amount,
			exchange_rate=self.get_exchange_rate(GoCardlessPayouts(self).get(gc_payout)),
		)

		return fees

	@staticmethod
	def get_base_amount(payout_items, payments):
		paid_amount = sum(
			flt(record.amount)
			for record in payout_items
			if (record.type == "payment_paid_out" and record.links.payment == payments)
		)
		return paid_amount / 100

	@staticmethod
	def get_fee_amount(payout_items, payments):
		fee_amount = sum(
			flt(record.amount)
			for record in payout_items
			if (
				(record.type == "gocardless_fee" or record.type == "app_fee")
				and record.links.payment == payments
			)
		)
		return abs(fee_amount) / 100

	@staticmethod
	def get_tax_amount(payout_items, payments):
		taxes = []
		for x in payout_items:
			if (x.type == "gocardless_fee" or x.type == "app_fee") and x.links.payment == payments:
				taxes.extend(x.taxes)

		return abs(sum(flt(x.get("amount")) for x in taxes)) / 100

	@staticmethod
	def get_exchange_rate(payout):
		return flt(getattr(payout.fx, "exchange_rate", 1) or 1)


# def get_gateway_controller(doc): @dokos
# 	payment_request = frappe.get_doc("Payment Request", doc)
# 	return frappe.db.get_value("Payment Gateway", payment_request.payment_gateway, "gateway_controller")


def handle_webhooks(**kwargs):
	integration_request = frappe.get_doc(kwargs.get("doctype"), kwargs.get("docname"))

	if integration_request.service_document in ["mandates", "payments"]:
		GoCardlessWebhookHandler(**kwargs)
	else:
		integration_request.handle_failure({"message": _("This type of event is not handled")}, "Not Handled")


# def gocardless_initialization(doc): @dokos
# 	gateway_controller = get_gateway_controller(doc)
# 	settings = frappe.get_doc("GoCardless Settings", gateway_controller)
# 	return settings.initialize_client()

# Copyright (c) 2024, Frappe Technologies and contributors
# For license information, please see license.txt

import re
from urllib.parse import quote_plus

import frappe
import requests
from frappe import _
from frappe.utils import call_hook_method, cstr, flt, get_url, urlencode, validate_email_address

from payments._microcks import microcks_base_url
from payments.payment_gateways.doctype.helloasso_settings.api import BASE_URI, SANDBOX_URI, HelloAssoAPI
from payments.utils import create_payment_gateway
from payments.utils.utils import PaymentGatewayController

PAYMENT_STATUSES = {
	"pending": [
		"Pending",
		"Unknown",
		"Registered",
		"Refunding",
		"Waiting",
		"Contested",
		"WaitingBankValidation",
		"WaitingBankWithdraw",
		"WaitingAuthentication",
		"Init",
	],
	"success": ["Authorized", "AuthorizedPreprod", "Corrected", "NoDonation"],
	"failure": ["Refused", "Error", "Refunded", "Canceled", "Abandoned", "Inconsistent"],
	"technical": ["Deleted"],
}

# The v2 unified ingress. The old per-gateway endpoint
# (payments.payment_gateways.doctype.helloasso_settings.webhooks) is deprecated but still answers, so
# URLs already registered in a HelloAsso back-office keep returning 200 instead of erroring.
WEBHOOK_ENDPOINT = "/api/method/payments.webhooks.handle?gateway="


class HelloAssoSettings(PaymentGatewayController):
	supported_currencies = ["EUR"]  # noqa: RUF012

	@property
	def payment_gateway_name(self) -> str:
		return f"HelloAsso-{self.gateway_name}"

	def validate(self):
		self.callback_url = get_url(f"{WEBHOOK_ENDPOINT}{quote_plus(self.payment_gateway_name)}")

		# The cached OAuth token belongs to a specific client on a specific host. Changing either
		# leaves a token that is silently wrong (a production token against the sandbox, say), so drop
		# it and let the next call mint a fresh one.
		if not self.is_new() and (
			self.has_value_changed("use_sandbox") or self.has_value_changed("client_id")
		):
			self.flags.token_is_stale = True

	def get_access_token(self):
		if not (self.client_id and self.client_secret):
			frappe.throw(_("Please register your client ID and client Secret"))

		connected_app = self.get_update_connected_app()

		token = connected_app.get_backend_app_token()

		return token

	def get_update_connected_app(self):
		connected_app = (
			frappe.get_doc("Connected App", self.connected_application)
			if self.connected_application
			else frappe.new_doc("Connected App")
		)

		# The OAuth handshake goes through a Connected App, whose token_uri is a *stored* full URL — so
		# it has to be routed through the Microcks seam too, or the tests would mint their token
		# against the real HelloAsso while every other call went to the mock.
		base_uri = microcks_base_url("HelloAsso") or (SANDBOX_URI if self.use_sandbox else BASE_URI)

		parameters = {
			"provider_name": "HelloAsso",
			"client_id": self.client_id,
			"client_secret": self.get_password("client_secret", raise_exception=False),
			"scopes": [],
			"authorization_uri": f"{base_uri}/oauth2/token",
			"token_uri": f"{base_uri}/oauth2/token",
		}

		connected_app.update(parameters)
		if not connected_app.query_parameters:
			connected_app.append("query_parameters", {"key": "grant_type", "value": "client_credentials"})

		connected_app.flags.ignore_permissions = True
		connected_app.save()

		if not self.connected_application:
			self.db_set("connected_application", connected_app.name)

		return connected_app

	def get_client(self):
		return HelloAssoAPI(self)

	def on_update(self):
		if self.flags.get("token_is_stale"):
			# The client or the host changed under the cached token; force a fresh one.
			self.get_client()._drop_cached_token()

		self.get_access_token()

		create_payment_gateway(
			self.payment_gateway_name, settings="HelloAsso Settings", controller=self.gateway_name
		)
		call_hook_method("payment_gateway_enabled", gateway=self.payment_gateway_name)

		self.get_organization_slug()

	def get_organization_slug(self):
		"""Resolve the organization that collects these payments.

		An account can manage several organizations. Only auto-fill when the choice is unambiguous —
		picking the first of several silently sends the money to the wrong association.
		"""
		organizations = self.get_client().get_organizations()
		if not organizations:
			return

		slugs = [o.get("organizationSlug") for o in organizations if o.get("organizationSlug")]
		if self.organization_slug in slugs:
			return

		if len(slugs) == 1:
			self.db_set("organization_slug", slugs[0])
		elif not self.organization_slug:
			frappe.msgprint(
				_(
					"Your HelloAsso account manages several organizations. Set the Organization Slug to one of: {0}"
				).format(", ".join(slugs)),
				title=_("Choose an organization"),
				indicator="orange",
			)

	# ---- webhook registration (partner accounts) -------------------------
	@frappe.whitelist()
	def register_webhook(self):
		"""Register the callback URL with HelloAsso and store the signing key it hands back.

		Partner-only. A plain organization account gets a 403 and must paste the URL into the HelloAsso
		back-office instead — in which case events arrive unsigned and the controller falls back to
		re-reading the state from the API (see HelloAssoController._accept_unsigned_webhook).
		"""
		self.check_permission("write")

		if not self.organization_slug:
			frappe.throw(_("Set the Organization Slug first."))

		try:
			result = self.get_client().put_partner_notification(self.organization_slug, self.callback_url)
		except requests.HTTPError as e:
			if e.response is not None and e.response.status_code in (401, 403):
				frappe.throw(
					_(
						"Your HelloAsso account is not a partner account, so the notification URL cannot be registered through the API. Copy the Callback URL above into your HelloAsso account, under Mon Compte > Intégrations et API."
					),
					title=_("Partner account required"),
				)
			raise

		if signature_key := (result or {}).get("signatureKey"):
			self.db_set("webhook_signature_key", signature_key)
			frappe.msgprint(
				_("Webhook registered. Notifications from HelloAsso will now be signed and verified."),
				indicator="green",
				alert=True,
			)
		else:
			frappe.msgprint(
				_(
					"Webhook registered, but HelloAsso returned no signature key. Notifications will be accepted as a hint only and the payment state will be re-read from the API."
				),
				indicator="orange",
			)

		return result

	@frappe.whitelist()
	def delete_webhook(self):
		self.check_permission("write")

		if not self.organization_slug:
			return

		self.get_client().delete_partner_notification(self.organization_slug)
		self.db_set("webhook_signature_key", None)
		frappe.msgprint(_("Webhook removed."), indicator="green", alert=True)

	def validate_transaction_currency(self, currency):
		if currency not in self.supported_currencies:
			frappe.throw(
				_(
					"Please select another payment method. HelloAsso does not support transactions in currency '{0}'"
				).format(currency)
			)

	def get_payment_url(self, **kwargs):
		data = kwargs
		return get_url(f"./helloasso_checkout?{urlencode(data)}")

	def get_payment_intent_link(self, **kwargs):
		data = kwargs
		payment_intent = self.create_payment_intent(**data)

		if payment_intent and payment_intent.get("redirectUrl"):
			return payment_intent.get("redirectUrl")
		else:
			return get_url("payment-failed")

	def create_payment_intent(self, **kwargs):
		if not self.organization_slug:
			frappe.throw(
				_(
					"The configuration of the HelloAsso checkout is not completed. This payment request can only be generated after its completion."
				)
			)

		client = self.get_client()
		back_url = get_url(uri=frappe.get_request_header("REQUEST_URI", ""))
		if not get_url(uri=frappe.get_request_header("REQUEST_URI", "")).startswith("https://"):
			frappe.throw(_("HelloAsso checkout can only be used on a secure HTTPS site."))

		url = f"organizations/{self.organization_slug}/checkout-intents"
		default_return_url = f"payment-return?reference_doctype={quote_plus(kwargs.get('reference_doctype'))}&reference_docname={quote_plus(kwargs.get('reference_docname'))}"
		params = {
			"totalAmount": round(flt(kwargs.get("amount")) * 100),
			"initialAmount": round(flt(kwargs.get("amount")) * 100),
			"itemName": kwargs.get("description"),
			"backUrl": back_url,
			"errorUrl": get_url("payment-failed"),
			"returnUrl": get_url(
				f"payment-return?payment_key={kwargs.get('payment_key')}"
				if kwargs.get("payment_key")
				else default_return_url
			),
			"containsDonation": False,  # TODO: Add option to HelloAsso Settings and webforms
			"payer": self.get_payer(**kwargs),
			"metadata": {
				"reference_docname": kwargs.get("reference_docname"),
				"reference_doctype": kwargs.get("reference_doctype"),
			},
		}
		if payment_intent := client.post(url, params):
			if frappe.db.has_column(kwargs.get("reference_doctype"), "transaction_reference"):
				frappe.db.set_value(
					kwargs["reference_doctype"],
					kwargs["reference_docname"],
					"transaction_reference",
					payment_intent.get("id"),
				)

			# For compatibility with web forms
			if frappe.db.has_column(kwargs.get("reference_doctype"), "reference_no"):
				frappe.db.set_value(
					kwargs["reference_doctype"],
					kwargs["reference_docname"],
					"reference_no",
					payment_intent.get("id"),
				)

			self.payment_session = self.get_or_create_payment_session(
				reference_doctype=kwargs.get("reference_doctype"),
				reference_docname=kwargs.get("reference_docname"),
				reference=payment_intent.get("id"),
			)
			self.payment_session.db_set("data", str(payment_intent))

			return payment_intent

	def get_payer(self, **kwargs):
		if kwargs.get("reference_doctype") == "Payment Request":
			payment_request = frappe.db.get_value(
				"Payment Request",
				kwargs.get("reference_docname"),
				["reference_doctype", "reference_name", "party"],
				as_dict=True,
			)
			contact = address = None
			if payment_request.reference_doctype in ["Sales Order", "Sales Invoice"]:
				reference_doc_contact = frappe.db.get_value(
					payment_request.reference_doctype, payment_request.reference_name, "contact_person"
				)
				reference_doc_address = frappe.db.get_value(
					payment_request.reference_doctype, payment_request.reference_name, "customer_address"
				)
				contact = frappe.db.get_value(
					"Contact", reference_doc_contact, ["first_name", "last_name", "email_id"], as_dict=True
				)
				address = frappe.db.get_value(
					"Address",
					reference_doc_address,
					["address_line1", "city", "pincode", "country"],
					as_dict=True,
				)

			if not (contact and address):
				# Payer is optional context for HelloAsso; skip it when the reference document has no
				# resolvable contact/address rather than raising UnboundLocalError / AttributeError.
				return {}

			return {
				"firstName": validate_first_last_name(contact.first_name),
				"lastName": validate_first_last_name(contact.last_name),
				"email": validate_email_address(contact.email_id),
				"dateOfBirth": None,
				"address": address.address_line1,
				"city": address.city,
				"zipCode": address.pincode,
				"country": get_iso_3166_1_country_code(address.country),
				"companyName": payment_request.party,
			}

		return {}

	def on_payment_success(self, payment_request_doctype: str, payment_request: str):
		status = self.process_payment(payment_request_doctype, payment_request)
		frappe.local.flags.redirect_location = "payment-success" if status == "Paid" else "payment-failed"
		raise frappe.Redirect

	def process_payment(self, payment_request_doctype: str, payment_request: str) -> str:
		"""Resolve the HelloAsso payment state for a Payment Request and drive on_payment_authorized.

		Shared by the browser return page (``on_payment_success``, which then redirects) and the
		webhook handler (which runs in the background and must not redirect). The authoritative state
		is always re-fetched from HelloAsso, so a forged webhook cannot fabricate a payment. Returns
		the resolved status: "Paid", "Failed" or "Pending".
		"""
		payment_request_doc = frappe.get_doc(payment_request_doctype, payment_request)
		payment = {}
		payment_intent_id = payment_request_doc.get("transaction_reference")
		if not payment_intent_id and (frappe.form_dict and frappe.form_dict.checkoutIntentId):
			payment_request_doc.db_set("transaction_reference", frappe.form_dict.checkoutIntentId)
			payment_intent_id = frappe.form_dict.checkoutIntentId

		if payment_intent_id:
			payment = self.get_processed_payment(payment_intent_id)

		status = "Pending"
		reference_no = None
		if payment:
			if payment.get("state") in PAYMENT_STATUSES["success"]:
				status = "Paid"
			elif payment.get("state") in PAYMENT_STATUSES["failure"]:
				status = "Failed"

			# HelloAsso ids are integers; Payment Request.set_as_paid is type-checked for str.
			reference_no = cstr(payment.get("id")) or None

		try:
			self.update_payment_session(payment_request_doc, status, reference_no, payment)
			payment_request_doc.run_method("on_payment_authorized", status=status, reference_no=reference_no)
			frappe.db.commit()  # To fix: Can currently be called from a GET method
		except Exception:
			frappe.log_error("HelloAsso payment entry creation error")
			frappe.db.commit()

		return status

	def get_processed_payment(self, ref: str):
		if not isinstance(ref, str):
			return {}

		client = self.get_client()
		url = f"organizations/{self.organization_slug}/checkout-intents/{ref}"
		payment_intent = client.get(url)

		if payments := payment_intent.get("order", {}).get("payments"):
			return next(iter(payments))


def validate_first_last_name(txt):
	if len(txt) == 1:
		return

	if any(char.isdigit() for char in txt):
		return

	if re.search(r"(.)\1\1", txt):
		return

	if not [char for char in txt if char in ("a", "e", "i", "o", "u")]:
		return

	if txt in [
		"firstname",
		"lastname",
		"unknown",
		"first_name",
		"last_name",
		"anonyme",
		"user",
		"admin",
		"name",
		"nom",
		"prénom",
		"test",
	]:
		return

	allowed_characters = r"^[A-Za-zÀ-ÖØ-öø-ÿ\'-]*$"
	if not bool(re.search(allowed_characters, txt)):
		return

	return txt


def get_iso_3166_1_country_code(country):
	import pycountry

	country_code = frappe.db.get_value("Country", country, "code")

	return pycountry.countries.get(alpha_3=country_code)


def _gateway_for(integration_request, reference_docname) -> str | None:
	"""Which Payment Gateway does this legacy webhook belong to?

	The Integration Request records the *settings* doc (``payment_gateway_controller``); the Payment
	Gateway is the record that points back at it. Fall back to the Payment Request when the log predates
	that field being set.
	"""
	if controller := integration_request.get("payment_gateway_controller"):
		if gateway := frappe.db.get_value("Payment Gateway", {"gateway_controller": controller}):
			return gateway

	if reference_docname and frappe.db.exists("Payment Request", reference_docname):
		return frappe.db.get_value("Payment Request", reference_docname, "payment_gateway")

	return None


def handle_webhooks(**kwargs):
	"""DEPRECATED — the v1 webhook handler.

	HelloAsso is a v2 gateway now (see ``payment_v2_controllers`` in hooks.py) and its events belong to
	``payments.webhooks.handle``, which owns the Payment Session Log's state machine. This endpoint
	stays alive only so a callback URL still registered in a HelloAsso back-office keeps returning 200
	instead of erroring — but it must not *act*, or the same payment would be driven through two state
	machines at once. It is removed once no site has the old URL configured.
	"""
	from payments.utils import is_v2_gateway

	integration_request = frappe.get_doc(kwargs.get("doctype"), kwargs.get("docname"))

	event = frappe.parse_json(integration_request.get("data") or "{}")
	metadata = event.get("metadata") or {}
	reference_doctype = metadata.get("reference_doctype")
	reference_docname = metadata.get("reference_docname")

	gateway = _gateway_for(integration_request, reference_docname)
	if gateway and is_v2_gateway(gateway):
		integration_request.handle_failure(
			{
				"message": _(
					"This HelloAsso account uses the current webhook endpoint. Update the notification URL in your HelloAsso account to the Callback URL shown in HelloAsso Settings."
				)
			},
			"Not Handled",
		)
		return

	# HelloAsso echoes the reference_doctype/reference_docname we attached to the checkout intent back
	# in the event metadata. Only act on events tied to one of our Payment Requests; everything else is
	# acknowledged as "Not Handled". Authenticity is guaranteed by re-querying HelloAsso in
	# process_payment (HelloAsso webhooks carry no signature), so a forged event cannot fake a payment.
	if reference_doctype != "Payment Request" or not reference_docname:
		integration_request.handle_failure({"message": _("This type of event is not handled")}, "Not Handled")
		return

	if not frappe.db.exists("Payment Request", reference_docname):
		integration_request.handle_failure(
			{"message": _("No Payment Request found for {0}").format(reference_docname)}, "Not Handled"
		)
		return

	controller_name = integration_request.get("payment_gateway_controller")
	if controller_name:
		controller = frappe.get_doc("HelloAsso Settings", controller_name)
	else:
		from payments.utils import get_payment_gateway_controller

		gateway = frappe.db.get_value("Payment Request", reference_docname, "payment_gateway")
		controller = get_payment_gateway_controller(gateway)

	try:
		controller.process_payment("Payment Request", reference_docname)
		integration_request.handle_success({"message": "OK"})
	except Exception:
		integration_request.handle_failure({"message": frappe.get_traceback()}, "Failed")
		raise

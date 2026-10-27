# Copyright (c) 2018, Frappe Technologies and contributors
# For license information, please see license.txt


import json
from urllib.parse import parse_qs

import frappe
import stripe
from frappe import _

TEST_EVENT_ID = "evt_00000000000000"


@frappe.whitelist(allow_guest=True)
def webhooks():
	account, event = get_verified_event(frappe.request)
	if not event:
		frappe.response.message = "Webhook signature verification failed"
		frappe.response.http_status_code = 400
		return

	# Handle the event
	try:
		doc = create_new_integration_log(event, account)

		frappe.enqueue(
			method="payments.payment_gateways.doctype.stripe_settings.stripe_settings.handle_webhooks",
			queue="long",
			timeout=600,
			is_async=True,
			**{"doctype": "Integration Request", "docname": doc.name},
		)

		frappe.response.message = "Webhook received and event type handled"
		frappe.response.http_status_code = 200
	except frappe.DuplicateEntryError:
		pass
		# if webhook is sent twice, make sure we don't trigger two actions


def get_verified_event(request):
	"""Return (account, event), with event None unless the signature matches the account's webhook secret."""
	account = get_account(request)
	if not account:
		return account, None

	secret = frappe.get_doc("Stripe Settings", account).get_password(
		fieldname="webhook_secret_key", raise_exception=False
	)
	if not secret:
		# Fail closed: an unsigned event could mark a payment as paid.
		frappe.log_error(
			message=_(
				"Stripe account {0} has no webhook secret key. Incoming webhooks are refused until the webhooks are registered again or the signing secret is entered."
			).format(account),
			title=_("Stripe webhook error"),
		)
		return account, None

	signature = request.headers.get("Stripe-Signature")
	if not signature:
		return account, None

	try:
		event = stripe.Webhook.construct_event(request.get_data(), signature, secret)
	except (ValueError, stripe.SignatureVerificationError):
		return account, None

	return account, event


def get_account(request):
	account = None
	if request.query_string:
		account = parse_qs(frappe.safe_decode(request.query_string)).get("account")
		if isinstance(account, list):
			account = account[0]

	if account:
		return account if frappe.db.exists("Stripe Settings", account) else None

	stripe_accounts = frappe.get_all("Stripe Settings", pluck="name")
	if len(stripe_accounts) == 1:
		return stripe_accounts[0]

	frappe.log_error(
		message=_("Please define your Stripe account in the webhook URL's query string"),
		title=_("Stripe webhook error"),
	)


def create_new_integration_log(event, account):
	integration_request = frappe.get_doc(
		{
			"doctype": "Integration Request",
			"request_description": "Webhook",
			"integration_request_service": "Stripe",
			"service_document": event.type.split(".")[0],
			"service_status": event.type.split(".")[-1],
			"service_id": event.data.object.get("id"),
			"data": json.dumps(event, indent=4),
			"payment_gateway_controller": account,
		}
	)

	if event.id != TEST_EVENT_ID:
		integration_request.flags._name = event.id

	integration_request.insert(ignore_permissions=True)
	frappe.db.commit()

	return integration_request

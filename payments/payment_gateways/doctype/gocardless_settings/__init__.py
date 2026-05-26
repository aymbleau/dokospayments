# Copyright (c) 2018, Frappe Technologies and contributors
# For license information, please see license.txt


import json
from urllib.parse import parse_qs

import frappe
from frappe import _
from gocardless_pro import webhooks as gocardless_webhooks
from gocardless_pro.errors import InvalidSignatureError


@frappe.whitelist(allow_guest=True)
def webhooks():
	r = frappe.request
	if not r:
		return

	account, events = get_events(r)
	for event in events:
		try:
			doc = create_new_integration_log(event, account)

			frappe.enqueue(
				method="payments.payment_gateways.doctype.gocardless_settings.gocardless_settings.handle_webhooks",
				queue="long",
				timeout=600,
				is_async=True,
				**{"doctype": "Integration Request", "docname": doc.name},
			)
		except Exception:
			frappe.log_error(_("GoCardless webhooks processing error"))

	frappe.response.message = "Webhook received and event type handled"
	frappe.response.http_status_code = 200


def get_events(request):
	account, secret = get_api_key(request)
	if not secret:
		return None, []
	received_signature = frappe.get_request_header("Webhook-Signature")
	payload = request.get_data()
	try:
		data = gocardless_webhooks.parse(payload, secret, received_signature)
		return account, data

	except InvalidSignatureError:
		frappe.log_error(_("GoCardless webhook error"))
	except Exception:
		frappe.log_error(_("GoCardless webhook error"))

	return None, []


def get_api_key(request):
	account = None
	if request.query_string:
		parsed_qs = parse_qs(frappe.safe_decode(request.query_string))
		account = parsed_qs.get("account")

		if isinstance(account, list):
			account = account[0]

	if account:
		return account, frappe.db.get_value("GoCardless Settings", account, "webhooks_secret")

	gocardless_accounts = frappe.get_all("GoCardless Settings")
	if len(gocardless_accounts) > 1:
		frappe.log_error(
			message=_("Please define your GoCardless account in the webhook URL's query string"),
			title=_("GoCardless webhook error"),
		)
	elif gocardless_accounts:
		return gocardless_accounts[0].get("name"), frappe.db.get_value(
			"GoCardless Settings", gocardless_accounts[0].get("name"), "webhooks_secret"
		)

	return None, None


def create_new_integration_log(event, account):
	integration_request = frappe.get_doc(
		{
			"doctype": "Integration Request",
			"request_description": "Webhook",
			"integration_request_service": "GoCardless",
			"service_document": event.attributes.get("resource_type"),
			"service_status": event.attributes.get("action"),
			"service_id": event.attributes.get("id"),
			"data": json.dumps(event.attributes, indent=4),
			"payment_gateway_controller": account,
		}
	)

	integration_request.flags._name = event.attributes.get("id")

	integration_request.insert(ignore_permissions=True, ignore_if_duplicate=True)
	frappe.db.commit()

	return integration_request

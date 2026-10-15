# Copyright (c) 2020, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import unittest
from json import dumps
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import frappe
from erpnext.accounts.doctype.payment_entry.test_payment_entry import create_customer
from erpnext.accounts.doctype.pos_invoice.test_pos_invoice import create_pos_invoice
from erpnext.accounts.doctype.pos_opening_entry.test_pos_opening_entry import create_opening_entry
from erpnext.accounts.doctype.pos_profile.test_pos_profile import make_pos_profile
from erpnext.stock.doctype.item.test_item import make_item
from frappe.utils import set_request

from payments.payment_gateways.doctype.mpesa_settings.mpesa_settings import (
	confirm_stk_payment,
	create_mode_of_payment,
	generate_stk_push,
	get_account_balance,
	process_balance_info,
	verify_transaction,
)
from payments.tests.utils import PaymentsTestSuite


@patch("payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.get_account_balance")
@patch("payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.generate_stk_push")
class TestMpesaSettings(PaymentsTestSuite):
	def setUp(self):
		# The gateway account, the "Mpesa-*" Mode of Payment and that mode's company row are all
		# created against the default company, while the POS invoices below are raised against Wind
		# Power LLC. ERPNext resolves a payment row's account from the Mode of Payment Account row
		# matching the invoice's company, so the default company must be Wind Power LLC before the
		# gateways are created, or that lookup finds no account and throws.
		self.enterContext(self.change_settings("Global Defaults", {"default_company": "Wind Power LLC"}))

		# verify_transaction now re-queries Safaricom to confirm the (unauthenticated) STK callback.
		# Default that confirmation to success so the callback tests below exercise the happy path;
		# the forged-callback test overrides it to False.
		self.enterContext(
			patch(
				"payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.confirm_stk_payment",
				return_value=True,
			)
		)

		# create payment gateway in setup
		create_mpesa_settings(payment_gateway_name="_Test")
		create_mpesa_settings(payment_gateway_name="_Account Balance")
		create_mpesa_settings(payment_gateway_name="Payment")

		self.customer = create_customer("_Test Customer", "USD")
		create_customer("_Test Customer KES", "KES")
		self.item = make_item(properties={"is_stock_item": 1}).name
		pos_profile = make_pos_profile(
			company="Wind Power LLC",
			cost_center="Main - WP",
			currency="USD",
			expense_account="Cost of Goods Sold - WP",
			income_account="Sales - WP",
			selling_price_list="Standard Selling",
			territory="United States",
			warehouse="Stores - WP",
			write_off_account="Write Off - WP",
			write_off_cost_center="Main - WP",
		)
		self.pos_profile = pos_profile

	def tearDown(self):
		frappe.db.rollback()
		# Only submitted entries can be cancelled; an already-cancelled one (left by a failed run)
		# would otherwise raise "Cannot edit cancelled document" and mask the real test result.
		for x in frappe.db.get_all("POS Opening Entry", filters={"docstatus": 1}):
			frappe.get_doc("POS Opening Entry", x.name).cancel()
		frappe.db.sql("delete from `tabMpesa Settings`")
		# mpesa settings adds this pos invoice only field to pos settings, so remove it before
		# the invoice type is restored, else pos settings fails to validate for sales invoice
		frappe.db.delete("POS Field", {"parent": "POS Settings", "fieldname": "request_for_payment"})
		frappe.db.sql("delete from `tabIntegration Request` where integration_request_service = 'Mpesa'")
		frappe.db.delete("POS Opening Entry")  # @dokos

	def test_creation_of_payment_gateway(self, mock_stk_push, mock_get_account_balance):
		mode_of_payment = create_mode_of_payment("Mpesa-_Test", payment_type="Phone")
		self.assertTrue(frappe.db.exists("Payment Gateway Account", {"payment_gateway": "Mpesa-_Test"}))
		self.assertTrue(mode_of_payment.name)
		self.assertEqual(mode_of_payment.type, "Phone")

	@patch("payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.MpesaConnector")
	def test_callback_url_carries_token(self, mock_connector, mock_stk_push, mock_get_account_balance):
		# run the real stk push so the callback url sent to mpesa is checked
		mock_stk_push.side_effect = generate_stk_push
		mock_connector.return_value.stk_push.side_effect = lambda **kwargs: (
			get_payment_request_response_payload(kwargs["amount"])
		)

		# the callback url is built from the request that starts the stk push
		set_request(method="POST", base_url="https://pos.example.com")
		frappe.get_doc("Mpesa Settings", "Payment").request_for_payment(
			payment_gateway="Mpesa-Payment", sender="0712345678", request_amount=100
		)

		stk_push_kwargs = mock_connector.return_value.stk_push.call_args.kwargs
		callback_url = urlparse(stk_push_kwargs["callback_url"])
		self.assertEqual(
			callback_url.path,
			"/api/method/payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.verify_transaction",
		)
		token = parse_qs(callback_url.query)["token"][0]

		# the callback handler must accept the token sent to mpesa
		checkout_id = frappe.get_last_doc(
			"Integration Request", {"integration_request_service": "Mpesa"}
		).name
		callback_response = get_payment_callback_payload(CheckoutRequestID=checkout_id)
		callback_response["Body"]["stkCallback"]["ResultCode"] = 1032
		verify_callback(callback_response, token)
		self.assertEqual(frappe.db.get_value("Integration Request", checkout_id, "status"), "Failed")

	@patch("payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.MpesaConnector")
	def test_balance_callback_url_carries_token(
		self, mock_connector, mock_stk_push, mock_get_account_balance
	):
		# run the real account balance request so the callback url sent to mpesa is checked
		mock_get_account_balance.side_effect = get_account_balance
		mock_connector.return_value.get_balance.return_value = get_test_account_balance_response()

		# the callback url is built from the request that starts the balance request
		set_request(method="POST", base_url="https://pos.example.com")
		frappe.get_doc("Mpesa Settings", "_Account Balance").get_account_balance_info()

		# the result url and the queue timeout url both go to the callback handler
		balance_args = mock_connector.return_value.get_balance.call_args.args
		self.assertEqual(balance_args[5], balance_args[6])
		callback_url = urlparse(balance_args[5])
		self.assertEqual(
			callback_url.path,
			"/api/method/payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.process_balance_info",
		)
		token = parse_qs(callback_url.query)["token"][0]

		# the callback handler must accept the token sent to mpesa
		verify_callback(get_account_balance_callback_payload(), token, process_balance_info)
		self.assertEqual(
			frappe.db.get_value("Integration Request", "AG_20200927_00007cdb1f9fb6494315", "status"),
			"Completed",
		)

	def test_processing_of_account_balance(self, mock_stk_push, mock_get_account_balance):
		mock_get_account_balance.return_value = get_test_account_balance_response()

		mpesa_doc = frappe.get_doc("Mpesa Settings", "_Account Balance")
		mpesa_doc.get_account_balance_info()
		callback_token = mock_get_account_balance.call_args.kwargs.get("callback_token")

		# forged callback without the token sent with the balance request must not change anything
		forged_response = get_account_balance_callback_payload()
		forged_response["Result"]["ResultParameters"]["ResultParameter"][0]["Value"] = (
			"Working Account|KES|1.00|1.00|0.00|0.00"
		)
		for token in (None, "wrong-token"):
			self.assertRaises(
				frappe.AuthenticationError, verify_callback, forged_response, token, process_balance_info
			)
		self.assertEqual(
			frappe.db.get_value("Integration Request", "AG_20200927_00007cdb1f9fb6494315", "status"), "Queued"
		)
		self.assertFalse(frappe.db.get_value("Mpesa Settings", "_Account Balance", "account_balance"))

		callback_response = get_account_balance_callback_payload()
		verify_callback(callback_response, callback_token, process_balance_info)
		integration_request = frappe.get_doc("Integration Request", "AG_20200927_00007cdb1f9fb6494315")

		# test integration request creation and successful update of the status on receiving callback response
		self.assertTrue(integration_request)
		self.assertEqual(integration_request.status, "Completed")

		# test formatting of account balance received as string to json with appropriate currency symbol
		mpesa_doc.reload()
		self.assertEqual(
			mpesa_doc.account_balance,
			dumps(
				{
					"Working Account": {
						"current_balance": "Sh 481,000.00",
						"available_balance": "Sh 481,000.00",
						"reserved_balance": "Sh 0.00",
						"uncleared_balance": "Sh 0.00",
					}
				}
			),
		)

		integration_request.delete()

	@PaymentsTestSuite.change_settings(
		"Accounts Settings", {"allow_multi_currency_invoices_against_single_party_account": 1}
	)
	# @dokos: a fully paid request makes set_as_paid create a Payment Entry against the draft POS
	# Invoice, which fails on dokos. The callback token checks run in the forged-callback test below.
	@unittest.skip("Skipped until MPesa is fully compatible with Dokos")
	def test_processing_of_callback_payload(self, mock_stk_push, mock_get_account_balance):
		callback_tokens = {}
		mock_stk_push.side_effect = mock_stk_push_response(callback_tokens)

		create_opening_entry(self.pos_profile, frappe.session.user)
		frappe.db.set_single_value("POS Settings", "invoice_type", "POS Invoice")
		mpesa_account = frappe.db.get_value(
			"Payment Gateway Account", {"payment_gateway": "Mpesa-Payment"}, "payment_account"
		)
		frappe.db.set_value("Account", mpesa_account, "account_currency", "KES")
		frappe.db.set_value("Customer", "_Test Customer", "default_currency", "KES")
		pos_invoice = create_pos_invoice(
			item=self.item,
			customer=self.customer,
			debit_to="Debtors - WP",
			warehouse="Stores - WP",
			cost_center="Main - WP",
			company="Wind Power LLC",
			income_account="Sales - WP",
			pos_profile=self.pos_profile.name,
			account_for_change_amount="Cash - WP",
			expense_account="Cost of Goods Sold - WP",
			do_not_submit=1,
		)
		pos_invoice.append(
			"payments", {"mode_of_payment": "Mpesa-Payment", "account": mpesa_account, "amount": 500}
		)
		pos_invoice.contact_mobile = "093456543894"
		pos_invoice.currency = "KES"
		pos_invoice.save()

		pr = pos_invoice.create_payment_request()
		# test payment request creation
		self.assertEqual(pr.payment_gateway, "Mpesa-Payment")

		# submitting payment request creates integration requests with random id
		integration_req_ids = frappe.get_all(
			"Integration Request",
			filters={
				"reference_doctype": pr.doctype,
				"reference_docname": pr.name,
			},
			pluck="name",
		)

		integration_req_id = integration_req_ids[0]

		# forged callback without the token sent with the stk push must not change anything
		forged_response = get_payment_callback_payload(
			Amount=500, CheckoutRequestID=integration_req_id, MpesaReceiptNumber="FAKE12345"
		)
		self.assertRaises(frappe.AuthenticationError, verify_callback, forged_response, None)
		self.assertRaises(frappe.AuthenticationError, verify_callback, forged_response, "wrong-token")
		self.assertNotEqual(
			frappe.db.get_value("Integration Request", integration_req_id, "status"), "Completed"
		)
		self.assertFalse(frappe.db.get_value("POS Invoice", pos_invoice.name, "mpesa_receipt_number"))

		callback_response = get_payment_callback_payload(Amount=500, CheckoutRequestID=integration_req_id)
		verify_callback(callback_response, callback_tokens[integration_req_id])
		# test creation of integration request
		integration_request = frappe.get_doc("Integration Request", integration_req_ids[0])

		# test integration request creation and successful update of the status on receiving callback response
		self.assertTrue(integration_request)
		self.assertEqual(integration_request.status, "Completed")

		pos_invoice.reload()
		integration_request.reload()
		self.assertEqual(pos_invoice.mpesa_receipt_number, "LGR7OWQX0R")
		self.assertEqual(integration_request.status, "Completed")

		# replaying the callback after the transaction is settled must not change anything
		replayed_response = get_payment_callback_payload(
			Amount=500, CheckoutRequestID=integration_req_id, MpesaReceiptNumber="FAKE12345"
		)
		verify_callback(replayed_response, callback_tokens[integration_req_id])
		replayed_response["Body"]["stkCallback"]["ResultCode"] = 1032
		verify_callback(replayed_response, callback_tokens[integration_req_id])
		self.assertEqual(
			frappe.db.get_value("Integration Request", integration_req_id, "status"), "Completed"
		)
		self.assertEqual(
			frappe.db.get_value("POS Invoice", pos_invoice.name, "mpesa_receipt_number"), "LGR7OWQX0R"
		)

		frappe.db.set_value("Customer", "_Test Customer", "default_currency", "")
		integration_request.delete()
		pr.reload()
		pr.cancel()
		pr.delete()
		pos_invoice.cancel()
		# pos_invoice.delete() @dokos: submitted documents cannot be deleted

	def test_forged_callback_rejected_when_query_unconfirmed(self, mock_stk_push, mock_get_account_balance):
		"""@dokos: a success callback that Safaricom's STK Push Query does not confirm must not mark
		the invoice paid, even when it carries a valid callback token."""
		callback_tokens = {}
		mock_stk_push.side_effect = mock_stk_push_response(callback_tokens)

		create_opening_entry(self.pos_profile, frappe.session.user)
		# The POS-invoice tests around this one are skipped on v5, so nothing else sets this up.
		frappe.db.set_single_value("POS Settings", "invoice_type", "POS Invoice")
		mpesa_account = frappe.db.get_value(
			"Payment Gateway Account", {"payment_gateway": "Mpesa-Payment"}, "payment_account"
		)
		frappe.db.set_value("Account", mpesa_account, "account_currency", "KES")
		pos_invoice = create_pos_invoice(
			item="_Test Item",
			customer="_Test Customer KES",
			debit_to="Debtors - WP",
			warehouse="Stores - WP",
			cost_center="Main - WP",
			company="Wind Power LLC",
			income_account="Sales - WP",
			pos_profile=self.pos_profile.name,
			account_for_change_amount="Cash - WP",
			expense_account="Cost of Goods Sold - WP",
			do_not_submit=1,
		)
		pos_invoice.append(
			"payments",
			{"mode_of_payment": "Mpesa-Payment", "account": mpesa_account, "amount": 500, "type": "Phone"},
		)
		pos_invoice.contact_mobile = "093456543894"
		pos_invoice.currency = "KES"
		pos_invoice.save()

		pr = pos_invoice.create_payment_request()
		integration_req_id = frappe.db.get_value(
			"Integration Request", {"reference_doctype": pr.doctype, "reference_docname": pr.name}, "name"
		)

		callback_response = get_payment_callback_payload(Amount=500, CheckoutRequestID=integration_req_id)
		# a callback without the token sent with the stk push is rejected before the query
		self.assertRaises(frappe.AuthenticationError, verify_callback, callback_response, None)
		self.assertRaises(frappe.AuthenticationError, verify_callback, callback_response, "wrong-token")
		self.assertEqual(frappe.db.get_value("Integration Request", integration_req_id, "status"), "Queued")

		# Override the setUp default: Safaricom does NOT confirm this transaction.
		with patch(
			"payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.confirm_stk_payment",
			return_value=False,
		):
			verify_callback(callback_response, callback_tokens[integration_req_id])

		integration_request = frappe.get_doc("Integration Request", integration_req_id)
		# The unconfirmed callback must be marked failed and must not have submitted the invoice.
		self.assertEqual(integration_request.status, "Failed")
		pr.reload()
		self.assertNotEqual(pr.status, "Paid")
		self.assertEqual(frappe.db.get_value("POS Invoice", pr.reference_name, "docstatus"), 0)

		frappe.db.get_value("Integration Request", integration_req_id)  # keep name referenced
		integration_request.delete()
		pr.cancel()
		pr.delete()

	def test_confirm_stk_payment(self, mock_stk_push, mock_get_account_balance):
		"""confirm_stk_payment returns True only for a ResultCode 0 from the STK Push Query, and
		False for any other result, a query error, or a non-Mpesa gateway."""
		with patch(
			"payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.MpesaConnector"
		) as MockConnector:
			query = MockConnector.return_value.stk_push_query

			query.return_value = {"ResultCode": 0}
			self.assertTrue(confirm_stk_payment("Mpesa-Payment", "ws_CO_confirmed"))

			query.return_value = {"ResultCode": 1032}
			self.assertFalse(confirm_stk_payment("Mpesa-Payment", "ws_CO_cancelled"))

			query.side_effect = Exception("Safaricom unavailable")
			self.assertFalse(confirm_stk_payment("Mpesa-Payment", "ws_CO_error"))

		# A missing / non-Mpesa gateway is never confirmed and makes no network call.
		self.assertFalse(confirm_stk_payment(None, "ws_CO_x"))
		self.assertFalse(confirm_stk_payment("Stripe-Stripe", "ws_CO_x"))

	@unittest.skip("Skipped until MPesa is fully compatible with Dokos")
	def test_processing_of_multiple_callback_payload(self, mock_stk_push, mock_get_account_balance):
		callback_tokens = {}
		mock_stk_push.side_effect = mock_stk_push_response(callback_tokens)

		create_opening_entry(self.pos_profile, frappe.session.user)
		frappe.db.set_single_value("POS Settings", "invoice_type", "POS Invoice")
		mpesa_account = frappe.db.get_value(
			"Payment Gateway Account", {"payment_gateway": "Mpesa-Payment"}, "payment_account"
		)
		frappe.db.set_value("Account", mpesa_account, "account_currency", "KES")
		frappe.db.set_value("Mpesa Settings", "Payment", "transaction_limit", "500")
		frappe.db.set_value("Customer", "_Test Customer", "default_currency", "KES")

		pos_invoice = create_pos_invoice(
			item=self.item,
			customer=self.customer,
			debit_to="Debtors - WP",
			warehouse="Stores - WP",
			cost_center="Main - WP",
			company="Wind Power LLC",
			income_account="Sales - WP",
			pos_profile=self.pos_profile.name,
			account_for_change_amount="Cash - WP",
			expense_account="Cost of Goods Sold - WP",
			do_not_submit=1,
		)
		pos_invoice.append(
			"payments", {"mode_of_payment": "Mpesa-Payment", "account": mpesa_account, "amount": 1000}
		)
		pos_invoice.contact_mobile = "093456543894"
		pos_invoice.currency = "KES"
		pos_invoice.save()

		pr = pos_invoice.create_payment_request()
		# test payment request creation
		self.assertEqual(pr.payment_gateway, "Mpesa-Payment")

		# submitting payment request creates integration requests with random id
		integration_req_ids = frappe.get_all(
			"Integration Request",
			filters={
				"reference_doctype": pr.doctype,
				"reference_docname": pr.name,
			},
			pluck="name",
		)

		# create random receipt nos and send it as response to callback handler
		mpesa_receipt_numbers = [frappe.utils.random_string(5) for d in integration_req_ids]

		integration_requests = []
		for i in range(len(integration_req_ids)):
			callback_response = get_payment_callback_payload(
				Amount=500,
				CheckoutRequestID=integration_req_ids[i],
				MpesaReceiptNumber=mpesa_receipt_numbers[i],
			)
			# handle response manually
			verify_callback(callback_response, callback_tokens[integration_req_ids[i]])
			# test completion of integration request
			integration_request = frappe.get_doc("Integration Request", integration_req_ids[i])
			self.assertEqual(integration_request.status, "Completed")
			integration_requests.append(integration_request)

		# check receipt number once all the integration requests are completed
		pos_invoice.reload()
		self.assertEqual(pos_invoice.mpesa_receipt_number, ", ".join(mpesa_receipt_numbers))

		frappe.db.set_value("Customer", "_Test Customer", "default_currency", "")
		[d.delete() for d in integration_requests]
		pr.reload()
		pr.cancel()
		pr.delete()
		pos_invoice.delete()

	@PaymentsTestSuite.change_settings(
		"Accounts Settings", {"allow_multi_currency_invoices_against_single_party_account": 1}
	)
	def test_processing_of_only_one_success_callback_payload(self, mock_stk_push, mock_get_account_balance):
		callback_tokens = {}
		mock_stk_push.side_effect = mock_stk_push_response(callback_tokens)

		create_opening_entry(self.pos_profile, frappe.session.user)
		frappe.db.set_single_value("POS Settings", "invoice_type", "POS Invoice")
		mpesa_account = frappe.db.get_value(
			"Payment Gateway Account", {"payment_gateway": "Mpesa-Payment"}, "payment_account"
		)
		frappe.db.set_value("Account", mpesa_account, "account_currency", "KES")
		frappe.db.set_value("Mpesa Settings", "Payment", "transaction_limit", "500")
		frappe.db.set_value("Customer", "_Test Customer", "default_currency", "KES")

		pos_invoice = create_pos_invoice(
			item=self.item,
			customer=self.customer,
			debit_to="Debtors - WP",
			warehouse="Stores - WP",
			cost_center="Main - WP",
			company="Wind Power LLC",
			income_account="Sales - WP",
			pos_profile=self.pos_profile.name,
			account_for_change_amount="Cash - WP",
			expense_account="Cost of Goods Sold - WP",
			do_not_submit=1,
		)
		pos_invoice.append(
			"payments", {"mode_of_payment": "Mpesa-Payment", "account": mpesa_account, "amount": 1000}
		)
		pos_invoice.contact_mobile = "093456543894"
		pos_invoice.currency = "KES"
		pos_invoice.save()

		pr = pos_invoice.create_payment_request()
		# test payment request creation
		self.assertEqual(pr.payment_gateway, "Mpesa-Payment")

		# submitting payment request creates integration requests with random id
		integration_req_ids = frappe.get_all(
			"Integration Request",
			filters={
				"reference_doctype": pr.doctype,
				"reference_docname": pr.name,
			},
			pluck="name",
		)

		# create random receipt nos and send it as response to callback handler
		mpesa_receipt_numbers = [frappe.utils.random_string(5) for d in integration_req_ids]

		callback_response = get_payment_callback_payload(
			Amount=500,
			CheckoutRequestID=integration_req_ids[0],
			MpesaReceiptNumber=mpesa_receipt_numbers[0],
		)
		# handle response manually
		verify_callback(callback_response, callback_tokens[integration_req_ids[0]])
		# test completion of integration request
		integration_request = frappe.get_doc("Integration Request", integration_req_ids[0])
		self.assertEqual(integration_request.status, "Completed")

		# now one request is completed
		# second integration request fails
		# now retrying payment request should make only one integration request again
		pr = pos_invoice.create_payment_request()
		new_integration_req_ids = frappe.get_all(
			"Integration Request",
			filters={
				"reference_doctype": pr.doctype,
				"reference_docname": pr.name,
				"name": ["not in", integration_req_ids],
			},
			pluck="name",
		)

		self.assertEqual(len(new_integration_req_ids), 1)

		frappe.db.set_value("Customer", "_Test Customer", "default_currency", "")
		frappe.db.sql("delete from `tabIntegration Request` where integration_request_service = 'Mpesa'")
		pr.reload()
		pr.cancel()
		pr.delete()
		pos_invoice.delete()


def mock_stk_push_response(callback_tokens):
	"""Mock the stk push API and record the callback token sent for each checkout request."""

	def stk_push(**kwargs):
		response = get_payment_request_response_payload(kwargs["request_amount"])
		callback_tokens[response["CheckoutRequestID"]] = kwargs.get("callback_token")
		return response

	return stk_push


def verify_callback(callback_response, token, handler=verify_transaction):
	"""Call the callback handler as if the request came to the callback url with the token."""
	set_request(method="POST", query_string={"token": token} if token else None)
	try:
		handler(**callback_response)
	finally:
		del frappe.local.request


def create_mpesa_settings(payment_gateway_name="Express"):
	if frappe.db.exists("Mpesa Settings", payment_gateway_name):
		return frappe.get_doc("Mpesa Settings", payment_gateway_name)

	doc = frappe.get_doc(
		dict(  # nosec
			doctype="Mpesa Settings",
			sandbox=1,
			payment_gateway_name=payment_gateway_name,
			consumer_key="5sMu9LVI1oS3oBGPJfh3JyvLHwZOdTKn",
			consumer_secret="VI1oS3oBGPJfh3JyvLHw",
			online_passkey="LVI1oS3oBGPJfh3JyvLHwZOd",
			till_number="174379",
		)
	)

	doc.insert(ignore_permissions=True)
	return doc


def get_test_account_balance_response():
	"""Response received after calling the account balance API."""
	return {
		"ResultType": 0,
		"ResultCode": 0,
		"ResultDesc": "The service request has been accepted successfully.",
		"OriginatorConversationID": "10816-694520-2",
		"ConversationID": "AG_20200927_00007cdb1f9fb6494315",
		"TransactionID": "LGR0000000",
		"ResultParameters": {
			"ResultParameter": [
				{"Key": "ReceiptNo", "Value": "LGR919G2AV"},
				{"Key": "Conversation ID", "Value": "AG_20170727_00004492b1b6d0078fbe"},
				{"Key": "FinalisedTime", "Value": 20170727101415},
				{"Key": "Amount", "Value": 10},
				{"Key": "TransactionStatus", "Value": "Completed"},
				{"Key": "ReasonType", "Value": "Salary Payment via API"},
				{"Key": "TransactionReason"},
				{"Key": "DebitPartyCharges", "Value": "Fee For B2C Payment|KES|33.00"},
				{"Key": "DebitAccountType", "Value": "Utility Account"},
				{"Key": "InitiatedTime", "Value": 20170727101415},
				{"Key": "Originator Conversation ID", "Value": "19455-773836-1"},
				{"Key": "CreditPartyName", "Value": "254708374149 - John Doe"},
				{"Key": "DebitPartyName", "Value": "600134 - Safaricom157"},
			]
		},
		"ReferenceData": {"ReferenceItem": {"Key": "Occasion", "Value": "aaaa"}},
	}


def get_payment_request_response_payload(Amount=500):
	"""Response received after successfully calling the stk push process request API."""

	CheckoutRequestID = frappe.utils.random_string(10)

	return {
		"MerchantRequestID": "8071-27184008-1",
		"CheckoutRequestID": CheckoutRequestID,
		"ResultCode": 0,
		"ResultDesc": "The service request is processed successfully.",
		"CallbackMetadata": {
			"Item": [
				{"Name": "Amount", "Value": Amount},
				{"Name": "MpesaReceiptNumber", "Value": "LGR7OWQX0R"},
				{"Name": "TransactionDate", "Value": 20201006113336},
				{"Name": "PhoneNumber", "Value": 254723575670},
			]
		},
	}


def get_payment_callback_payload(
	Amount=500, CheckoutRequestID="ws_CO_061020201133231972", MpesaReceiptNumber="LGR7OWQX0R"
):
	"""Response received from the server as callback after calling the stkpush process request API."""
	return {
		"Body": {
			"stkCallback": {
				"MerchantRequestID": "19465-780693-1",
				"CheckoutRequestID": CheckoutRequestID,
				"ResultCode": 0,
				"ResultDesc": "The service request is processed successfully.",
				"CallbackMetadata": {
					"Item": [
						{"Name": "Amount", "Value": Amount},
						{"Name": "MpesaReceiptNumber", "Value": MpesaReceiptNumber},
						{"Name": "Balance"},
						{"Name": "TransactionDate", "Value": 20170727154800},
						{"Name": "PhoneNumber", "Value": 254721566839},
					]
				},
			}
		}
	}


def get_account_balance_callback_payload():
	"""Response received from the server as callback after calling the account balance API."""
	return {
		"Result": {
			"ResultType": 0,
			"ResultCode": 0,
			"ResultDesc": "The service request is processed successfully.",
			"OriginatorConversationID": "16470-170099139-1",
			"ConversationID": "AG_20200927_00007cdb1f9fb6494315",
			"TransactionID": "OIR0000000",
			"ResultParameters": {
				"ResultParameter": [
					{"Key": "AccountBalance", "Value": "Working Account|KES|481000.00|481000.00|0.00|0.00"},
					{"Key": "BOCompletedTime", "Value": 20200927234123},
				]
			},
			"ReferenceData": {
				"ReferenceItem": {
					"Key": "QueueTimeoutURL",
					"Value": "https://internalsandbox.safaricom.co.ke/mpesa/abresults/v1/submit",
				}
			},
		}
	}

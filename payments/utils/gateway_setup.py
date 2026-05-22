import frappe
from frappe import _


@frappe.whitelist()
def get_gateway_setup_data(doctype, name=None):
	"""Return Payment Gateway Account and Mode of Payment data for a gateway settings form."""
	filters = {"gateway_settings": doctype}
	if name:
		filters["gateway_controller"] = name
	payment_gateway = frappe.db.get_value(
		"Payment Gateway",
		filters,
		"name",
	)

	if not payment_gateway:
		return {"payment_gateway": None, "accounts": [], "modes_of_payment": []}

	accounts = frappe.get_all(
		"Payment Gateway Account",
		filters={"payment_gateway": payment_gateway},
		fields=["name", "payment_account", "currency", "is_default", "company", "payment_channel"],
	)

	mop_rows = frappe.get_all(
		"Mode of Payment Account",
		filters={"payment_gateway": payment_gateway},
		fields=["parent", "company", "default_account", "fee_account", "tax_account", "cost_center"],
	)

	modes_of_payment = {}
	for row in mop_rows:
		if row.parent not in modes_of_payment:
			modes_of_payment[row.parent] = {"name": row.parent, "accounts": []}
		modes_of_payment[row.parent]["accounts"].append(row)

	return {
		"payment_gateway": payment_gateway,
		"accounts": accounts,
		"modes_of_payment": list(modes_of_payment.values()),
	}


@frappe.whitelist()
def update_payment_account(account_name, payment_account):
	"""Update the payment_account field on a Payment Gateway Account record."""
	frappe.has_permission("Payment Gateway Account", "write", throw=True)
	doc = frappe.get_doc("Payment Gateway Account", account_name)
	doc.payment_account = payment_account
	doc.save(ignore_permissions=False)
	return doc.name


@frappe.whitelist()
def create_gateway_account(payment_gateway, company, payment_account, currency=None, is_default=0):
	"""Create a new Payment Gateway Account linked to the given gateway."""
	frappe.has_permission("Payment Gateway Account", "create", throw=True)
	doc = frappe.new_doc("Payment Gateway Account")
	doc.payment_gateway = payment_gateway
	doc.company = company
	doc.payment_account = payment_account
	if currency:
		doc.currency = currency
	doc.is_default = is_default
	doc.insert(ignore_permissions=False)
	return doc.name

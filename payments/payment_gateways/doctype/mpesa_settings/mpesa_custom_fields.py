import frappe
from frappe import _

from payments.utils import create_missing_custom_fields


def create_custom_pos_fields():
	"""Create custom fields corresponding to POS Settings and the POS invoice type."""
	# For translations
	__ = _("Request for Payment")
	__ = _("Mpesa Receipt Number")
	__ = _("Mobile No")

	request_for_payment = {
		"fieldname": "request_for_payment",
		"label": "Request for Payment",
		"fieldtype": "Button",
		"hidden": 1,
		"insert_after": "contact_email",
	}
	mpesa_receipt_number = {
		"fieldname": "mpesa_receipt_number",
		"label": "Mpesa Receipt Number",
		"fieldtype": "Data",
		"read_only": 1,
		"insert_after": "company",
	}
	# POS Settings validates that every one of its POS fields exists on the configured
	# invoice type, so the button has to be on both types it can be pointed at.  @dokos
	pos_fields = {
		"Sales Invoice": [request_for_payment],
		"POS Invoice": [request_for_payment, mpesa_receipt_number],
	}
	create_missing_custom_fields(pos_fields)

	record_dict = [
		{
			"doctype": "POS Field",
			"fieldname": "contact_mobile",
			"label": "Mobile No",
			"fieldtype": "Data",
			"options": "Phone",
			"parenttype": "POS Settings",
			"parent": "POS Settings",
			"parentfield": "invoice_fields",
		},
		{
			"doctype": "POS Field",
			"fieldname": "request_for_payment",
			"label": "Request for Payment",
			"fieldtype": "Button",
			"parenttype": "POS Settings",
			"parent": "POS Settings",
			"parentfield": "invoice_fields",
		},
	]
	create_pos_settings(record_dict)


def create_pos_settings(record_dict):
	for record in record_dict:
		if frappe.db.exists("POS Field", {"fieldname": record.get("fieldname")}):
			continue
		frappe.get_doc(record).insert()

import frappe


@frappe.whitelist()
def callback():
	frappe.log_error("callback", frappe.form_dict)
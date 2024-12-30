import frappe


def get_context():
	frappe.log_error("SUMUP", frappe.form_dict)

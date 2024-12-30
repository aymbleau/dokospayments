# Copyright (c) 2024, Frappe Technologies and contributors
# For license information, please see license.txt

# import frappe
from frappe.model.document import Document


class SumupSettings(Document):
	def get_secret_key(self):
		return self.get_password("secret_key", raise_exception=False)

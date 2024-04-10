from requests.auth import HTTPBasicAuth

import frappe

from frappe.integrations.utils import make_get_request, make_post_request

class StancerAPI:
	def __init__(self, gateway):
		self.base = "https://api.stancer.com/v2/"
		self.gateway = gateway
		self.auth = HTTPBasicAuth(gateway.get_secret_key(), None)

	def get(self, params={}):
		return make_get_request(
			url=f"{self.base}{self.url}",
			auth=self.auth,
			params=params
		)


	def post(self, data={}):
		return make_post_request(
			url=f"{self.base}{self.url}",
			auth=self.auth,
			json=data
		)


	def get_list(self, params={}):
		return self.get(params)


	def create(self, data):
		return self.post(data)


	def update(self, data):
		return self.post(data)
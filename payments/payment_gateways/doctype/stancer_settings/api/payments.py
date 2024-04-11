from payments.payment_gateways.doctype.stancer_settings.api.base import StancerAPI

class StancerPaymentsAPI(StancerAPI):
	def __init__(self, gateway):
		super().__init__(gateway)
		self.url = "payments"

	def get_one(self, id):
		self.url = f"payments/{id}"
		return super().get()

	def get_refunds(self, id, params={}):
		self.url = f"payments/{id}/refunds"
		return self.get_list(params)

	def get_disputes(self, id, params={}):
		self.url = f"payments/{id}/disputes"
		return self.get_list(params)

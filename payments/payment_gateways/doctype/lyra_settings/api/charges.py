from payments.payment_gateways.doctype.lyra_settings.api.base import LyraAPI


class LyraChargesAPI(LyraAPI):
	def create_payment_order(self, payload: dict) -> dict:
		"""Create a payment link (hosted payment page). Returns the answer with ``paymentURL``."""
		return self.post("Charge/CreatePaymentOrder", payload)

	def create_payment(self, payload: dict) -> dict:
		"""Server-to-server payment (used for off-session charges with a saved token)."""
		return self.post("Charge/CreatePayment", payload)

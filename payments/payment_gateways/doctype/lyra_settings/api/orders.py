from payments.payment_gateways.doctype.lyra_settings.api.base import LyraAPI


class LyraOrdersAPI(LyraAPI):
	def get(self, order_id: str) -> dict:
		"""Return the Payment object (all transactions) for an ``orderId``. Used by the reconciler."""
		return self.post("Order/Get", {"orderId": order_id})

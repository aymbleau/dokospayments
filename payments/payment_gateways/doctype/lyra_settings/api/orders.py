from payments.payment_gateways.doctype.lyra_settings.api.base import LyraAPI, LyraAPIError

# What Order/Get answers — rather than an order carrying an empty ``transactions`` list — for a payment
# order nobody has paid yet.
_NO_TRANSACTION_YET = "PSP_010"


class LyraOrdersAPI(LyraAPI):
	def get(self, order_id: str) -> dict:
		"""Return the Payment object (all transactions) for an ``orderId``. Used by the reconciler.

		An order nobody has paid yet comes back as an order with no transactions, which is what its
		PSP_010 answer means and what every caller here reads it as. Letting that answer raise aborted
		every poll of an unpaid order.
		"""
		try:
			return self.post("Order/Get", {"orderId": order_id}, expected_errors=(_NO_TRANSACTION_YET,))
		except LyraAPIError as error:
			if error.error_code != _NO_TRANSACTION_YET:
				raise
			return {}

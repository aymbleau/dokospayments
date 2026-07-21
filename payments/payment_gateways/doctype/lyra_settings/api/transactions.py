from payments.payment_gateways.doctype.lyra_settings.api.base import LyraAPI


class LyraTransactionsAPI(LyraAPI):
	def get(self, uuid: str) -> dict:
		return self.post("Transaction/Get", {"uuid": uuid})

	def cancel_or_refund(self, uuid: str, amount: int, currency: str, comment: str | None = None) -> dict:
		"""Cancel (if not yet captured) or refund (if captured) a transaction. ``amount`` in minor units."""
		payload = {"uuid": uuid, "amount": amount, "currency": currency, "resolutionMode": "AUTO"}
		if comment:
			payload["comment"] = comment
		return self.post("Transaction/CancelOrRefund", payload)

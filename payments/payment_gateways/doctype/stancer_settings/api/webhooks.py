from dataclasses import dataclass

import frappe

from payments.payment_gateways.doctype.stancer_settings.api.base import StancerAPI


class StancerWebhooksAPI(StancerAPI):
	def __init__(self, gateway):
		super().__init__(gateway)
		self.url = "webhooks"

	def enable(self, id):
		return self._update(id, dict(enabled=True))

	def disable(self, id):
		return self._update(id, dict(enabled=False))

	def delete(self, id):
		self.url = f"webhooks/{id}"
		try:
			return super().delete()
		finally:
			self.url = "webhooks"

	def _update(self, id, data):
		self.url = f"webhooks/{id}"
		try:
			return self.update(data)
		finally:
			self.url = "webhooks"


@dataclass
class StancerWebhook(frappe._dict):
	url: str | None
	enabled: bool | None = True

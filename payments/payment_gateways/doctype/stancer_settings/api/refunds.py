from dataclasses import dataclass

import frappe

from payments.payment_gateways.doctype.stancer_settings.api.base import StancerAPI


class StancerRefundsAPI(StancerAPI):
	def __init__(self, gateway):
		super().__init__(gateway)
		self.url = "refunds"

	def get_one(self, id):
		self.url = f"refunds/{id}"
		return super().get()


@dataclass
class StancerRefunds(frappe._dict):
	amount: int
	payment: str | None = None

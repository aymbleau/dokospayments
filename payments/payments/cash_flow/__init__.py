# Copyright (c) 2026, Dokos SAS and contributors
# For license information, please see license.txt

"""Cash flow forecast sources contributed by the payments app.

Registered on ERPNext's ``cash_flow_forecast_providers`` hook, so the forecast
engine picks them up without erpnext knowing this app exists.
"""


def get_providers():
	return {"Inflow": ["payments.payments.cash_flow.payouts.Payouts"]}

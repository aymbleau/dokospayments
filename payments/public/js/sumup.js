frappe.provide("payments.sumup")

payments.sumup = {
	is_sumup_enabled: function() {
		return frappe.db.get_single_value("Sumup Settings", "enabled").then(r => Boolean(r))
	},
	open_sumup_app: function(total, currency, title, mobile_no, email, transaction_id) {
		frappe.model.with_doc("Sumup Settings", "Sumup Settings", () => {
			const settings = frappe.get_doc("Sumup Settings", "Sumup Settings")
			const callback_url = `${window.location.origin}/sumup`
			try {
				let args = {
					"affiliate-key": settings.affiliate_key,
					"app-id": settings.app_id,
					"total": total,
					"currency": currency,
					"title": title,
					"skip-screen-success": Boolean(settings.skip_success_screen),
					"foreign-tx-id": transaction_id,
					"callback": callback_url
				}

				if (email) {
					Object.assign(args, {
						"receipt-email": email
					})
				}

				if (mobile_no) {
					Object.assign(args, {
						"receipt-mobilephone": mobile_no
					})
				}
				const url_params = new URLSearchParams(args).toString();
				console.log(url_params)
				//window.location = `sumupmerchant://pay/1.0?${url_params}`
			} catch(e) {
				console.warn(e);
			}
		})
	},
	supported_currencies: [
		"EUR",
		"GBP",
		"USD",
		"BRL",
		"CLP",
		"PLN",
		"CHF",
		"SEK",
		"CZK",
		"NOK",
		"DKK",
		"HUF",
		"BGN"
	]
}
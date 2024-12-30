frappe.provide("payments.sumup")

payments.sumup = {
	open_sumup_app: function(total, currency, title, mobile_no, email, transaction_id) {
		frappe.model.with_doc("Sumup Settings", "Sumup Settings", () => {
			const settings = frappe.get_doc("Sumup Settings", "Sumup Settings")
			const callback_url = `${window.location.origin}/sumup`
			try {
				window.location = `sumupmerchant://pay/1.0?affiliate-key=${settings.affiliate_key}&app-id=${settings.app_id}&total=${total}&currency=${currency}&title=${title}&receipt-mobilephone=${mobile_no}&receipt-email=${email}&foreign-tx-id=${transaction_id}&callback=${callback_url}`
			} catch(e) {
				console.warn(e);
			}
		})
	}
}
frappe.provide("payments.sumup");

frappe.ui.form.on("Payment Request", {
	refresh(frm) {
		if (
			["Requested", "Pending"].includes(frm.doc.status) &&
			frm.doc.payment_gateway &&
			frm.doc.transaction_reference
		) {
			frappe.db.get_value(
				"Payment Gateway",
				frm.doc.payment_gateway,
				"gateway_settings",
				(r) => {
					if (
						["Stancer Settings", "HelloAsso Settings"].includes(
							r.gateway_settings
						)
					) {
						frm.add_custom_button(__("Update payment status"), function () {
							frappe
								.call({
									method: "payments.utils.utils.update_payment_request_status",
									args: {
										payment_request: frm.doc.name,
									},
									freeze: true,
								})
								.then(() => {
									frm.reload_doc();
								});
						});
					}
				}
			);
		}

		if (frappe.is_mobile()) {
			frm.trigger("show_sumup_button")
		}
	},

	show_sumup_button(frm) {
		frm.add_custom_button(__("Pay with SumUp"), function () {
			payments.sumup.open_sumup_app(
				total=frm.doc.grand_total,
				currency=frm.doc.currency,
				title=frm.doc.subject,
				//mobile_no=frm.doc.email_to,
				email=frm.doc.email_to,
				transaction_id=frm.doc.name
			)
		})
	}
});

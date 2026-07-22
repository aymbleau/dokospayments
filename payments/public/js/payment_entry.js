frappe.ui.form.on("Payment Entry", {
	refresh(frm) {
		frm.trigger("add_refund_button");
	},

	add_refund_button(frm) {
		if (frm.doc.payment_request) {
			frappe.call({
				method: "payments.overrides.payment_entry.can_be_refunded",
				args: {
					doc: frm.doc
				}
			}).then(r => {
				if (r.message) {
					frm.page.add_inner_button(__("Refund"), () =>
						frm.trigger("trigger_refund")
					, null, "primary");
				}
			})
		}
	},

	// Both the credit note and the gateway refund are hard to reverse, so the button only
	// arms the action — the refund itself runs from execute_refund after explicit confirmation.
	trigger_refund(frm) {
		const amount = format_currency(
			frm.doc.total_allocated_amount,
			frm.doc.paid_from_account_currency
		)

		const actions = [
			__("refund {0} to the customer via the payment gateway", [amount])
		]

		// The server only books a credit note when the payment is allocated to a reference,
		// so only promise one when there actually is an invoice to credit.
		const reference = frm.doc.references && frm.doc.references[0]
		if (reference) {
			actions.unshift(
				__("issue a credit note against {0}", [
					frappe.utils.escape_html(reference.reference_name)
				])
			)
		}

		const message = `
			<p>${__("This action will:")}</p>
			<ul>${actions.map(line => `<li>${line}</li>`).join("")}</ul>
			<p>${__("Please confirm that you wish to proceed.")}</p>
		`

		frappe.warn(
			__("Confirm refund"),
			message,
			() => frm.trigger("execute_refund"),
			__("Refund")
		)
	},

	execute_refund(frm) {
		frappe.show_alert({
			message: __("Refund in progress"),
			indicator: "orange"
		})
		frappe.call({
			method: "payments.overrides.payment_entry.refund_payment",
			args: {
				doc: frm.doc
			}
		}).then(r => {
			if (!r.exc) {
				frappe.show_alert({
					message: __("Refund completed"),
					indicator: "green"
				})
				frm.refresh()
			}
		})
	}
})

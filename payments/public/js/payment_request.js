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
  },
});

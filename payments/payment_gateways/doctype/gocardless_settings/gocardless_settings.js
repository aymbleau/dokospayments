// Copyright (c) 2018, Frappe Technologies and contributors
// For license information, please see license.txt

frappe.ui.form.on("GoCardless Settings", {
  refresh: function (frm) {
    payments.render_gateway_setup_section(frm);
    frm.trigger("show_webhook_url");
  },

  show_webhook_url(frm) {
    if (frm.is_new() || !frm.doc.webhook_url) return;

    frm.add_custom_button(
      __("Copy Webhook URL"),
      () => {
        frappe.utils.copy_to_clipboard(frm.doc.webhook_url);
      },
      __("Webhooks")
    );
  },
});

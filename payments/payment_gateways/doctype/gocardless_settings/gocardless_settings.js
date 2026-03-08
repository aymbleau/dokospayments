// Copyright (c) 2018, Frappe Technologies and contributors
// For license information, please see license.txt

frappe.ui.form.on("GoCardless Settings", {
  refresh: function (frm) {
    payments.render_gateway_setup_section(frm);
  },
});

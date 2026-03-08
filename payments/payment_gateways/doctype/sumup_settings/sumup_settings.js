// Copyright (c) 2024, Frappe Technologies and contributors
// For license information, please see license.txt

frappe.ui.form.on("Sumup Settings", {
  refresh(frm) {
    payments.render_gateway_setup_section(frm);
  },
});

// Copyright (c) 2026, Dokos SAS and contributors
// For license information, please see license.txt

frappe.ui.form.on("Lyra Settings", {
  refresh(frm) {
    payments.render_gateway_setup_section(frm);
    frm.trigger("show_webhook_url");

    if (!frm.is_new()) {
      frm.add_custom_button(
        __("Import settlement file (JRFI)"),
        () => frm.trigger("import_jrfi"),
        __("Payouts")
      );
    }
  },

  show_webhook_url(frm) {
    if (frm.is_new() || !frm.doc.webhook_url) return;

    frm.add_custom_button(
      __("Copy Notification URL"),
      () => {
        frappe.utils.copy_to_clipboard(frm.doc.webhook_url);
      },
      __("Notifications")
    );
  },

  import_jrfi(frm) {
    const dialog = new frappe.ui.Dialog({
      title: __("Import a Lyra settlement file (JRFI)"),
      fields: [
        {
          fieldname: "file",
          label: __("JRFI file"),
          fieldtype: "Attach",
          reqd: 1,
          description: __("The JRFI journal pulled from Lyra Collect for one bank wire."),
        },
      ],
      primary_action_label: __("Import"),
      primary_action(values) {
        dialog.hide();
        frappe.dom.freeze(__("Importing settlement file…"));
        // The Attach field gives a file URL; read its text and hand it to the server parser.
        fetch(values.file)
          .then((response) => response.text())
          .then((content) => frm.call("import_jrfi", { content }))
          .then((r) => {
            frappe.dom.unfreeze();
            show_jrfi_result(r && r.message);
          })
          .catch((error) => {
            frappe.dom.unfreeze();
            frappe.msgprint({
              title: __("Import failed"),
              message: (error && error.message) || __("Could not read the settlement file."),
              indicator: "red",
            });
          });
      },
    });
    dialog.show();
  },
});

function show_jrfi_result(result) {
  if (!result) return;

  if (result.already_imported) {
    frappe.msgprint({
      title: __("Already imported"),
      message: __("This wire was already imported as {0}.", [result.payout]),
      indicator: "blue",
    });
  } else {
    const lines = [
      __("Payout {0} created — {1} items, {2} matched, {3} unmatched.", [
        result.payout,
        result.items,
        result.matched,
        result.unmatched,
      ]),
    ];
    if (result.discrepancy) {
      lines.push(__("Flagged as Discrepancy — review the amounts before booking."));
    }
    (result.warnings || []).forEach((warning) => lines.push(frappe.utils.escape_html(warning)));
    frappe.msgprint({
      title: __("JRFI imported"),
      message: lines.join("<br>"),
      indicator: result.discrepancy ? "orange" : "green",
    });
  }

  frappe.set_route("Form", "Payout", result.payout);
}

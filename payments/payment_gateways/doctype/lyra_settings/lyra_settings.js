// Copyright (c) 2026, Dokos SAS and contributors
// For license information, please see license.txt

frappe.ui.form.on("Lyra Settings", {
  refresh(frm) {
    payments.render_gateway_setup_section(frm);
    frm.trigger("show_webhook_url");
    render_settlement_pull_section(frm);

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

// ── Settlement pull (Dokos Data Hub) ────────────────────────────────────────

function render_settlement_pull_section(frm) {
  if (frm.is_new()) return;

  frappe
    .call({
      method:
        "payments.payment_gateways.doctype.lyra_settings.lyra_settings.get_settlement_pull_status",
      args: { gateway_settings: frm.doc.name },
    })
    .then((r) => render_settlement_pull_panel(frm, r && r.message));
}

function render_settlement_pull_panel(frm, status) {
  if (!status) return;

  const body = frm.dashboard.add_section(
    build_settlement_pull_html(status),
    __("Settlement pull")
  );
  frm.dashboard.show();

  const container = body instanceof $ ? body[0] : body;
  const button = container.querySelector("[data-action='configure-settlement-pull']");
  if (button) button.addEventListener("click", () => configure_settlement_pull(frm, status));
}

function build_settlement_pull_html(status) {
  if (!status.ddh_installed) {
    return `
      <div class="gws-section">
        <div class="gws-empty">
          ${frappe.utils.icon("file", "md")}
          <div>${__("Pulling settlement files from Lyra requires the Dokos Data Hub app, which is not installed on this site.")}</div>
          <div class="text-muted" style="font-size:12px">
            ${__('Until then, "Import settlement file (JRFI)" is how a wire gets booked.')}
          </div>
        </div>
      </div>`;
  }

  const label = status.connection ? __("Edit credentials") : __("Configure settlement pull");
  const disabled = status.can_configure
    ? ""
    : `disabled title="${frappe.utils.escape_html(
        __("Requires permission to manage DDH Connections")
      )}"`;
  const button = `
    <button class="btn btn-xs ${status.connection ? "btn-default" : "btn-primary"}"
      data-action="configure-settlement-pull" ${disabled}>
      ${frappe.utils.icon("settings", "xs")} ${label}
    </button>`;

  if (!status.connection) {
    return `
      <div class="gws-section">
        <div class="gws-empty">
          ${frappe.utils.icon("file", "md")}
          <div>${__("Lyra drops one JRFI settlement file per bank wire on its SFTP server.")}</div>
          <div class="text-muted" style="font-size:12px">
            ${__("Connect it once and every wire is booked overnight.")}
          </div>
          ${button}
        </div>
      </div>`;
  }

  const rows = status.signals
    .map((signal) => {
      const pill = signal.ok ? "gws-pill-green" : "gws-pill-red";
      const link = signal.link
        ? ` <a href="${frappe.utils.escape_html(signal.link.href)}">${frappe.utils.escape_html(
            signal.link.label
          )}</a>`
        : "";
      return `
        <div class="gws-mop-row">
          <span class="gws-mop-name">${frappe.utils.escape_html(signal.label)}</span>
          <span class="gws-mop-meta">
            <span class="gws-pill ${pill}">
              ${frappe.utils.icon(signal.ok ? "check" : "x", "xs")}
            </span>
            <!-- Its own column: the shared row wraps, and a detail long enough to do so would
                 otherwise drop below the pill and read as a paragraph of its own. -->
            <span style="flex:1">${frappe.utils.escape_html(signal.detail)}${link}</span>
          </span>
        </div>`;
    })
    .join("");

  const link = `/app/ddh-connection/${encodeURIComponent(status.connection)}`;
  const name = frappe.utils.escape_html(status.connection);
  return `
    <div class="gws-section">
      <div class="gws-section-header">
        <span class="gws-section-label">${__("Connection")}</span>
        <span class="gws-gateway-name" style="flex:1; margin-left: 8px">
          <a href="${link}" target="_blank">${name}</a>
        </span>
        ${button}
      </div>
      <div class="gws-mop-list">${rows}</div>
    </div>`;
}

function configure_settlement_pull(frm, status) {
  const dialog = new frappe.ui.Dialog({
    title: status.connection
      ? __("Edit the settlement pull credentials")
      : __("Configure the settlement pull"),
    fields: [
      {
        fieldname: "host",
        label: __("SFTP host"),
        fieldtype: "Data",
        reqd: 1,
        default: status.host,
        description: __("Lyra Collect merchants share one host; PayZen and Systempay have their own."),
      },
      {
        fieldname: "username",
        label: __("Username"),
        fieldtype: "Data",
        reqd: 1,
        default: status.username,
        description: __("The SFTP account Lyra sent when it activated the settlement feed."),
      },
      {
        fieldname: "password",
        label: __("Password"),
        fieldtype: "Password",
        reqd: status.connection ? 0 : 1,
        description: status.connection ? __("Leave empty to keep the stored password.") : "",
      },
    ],
    primary_action_label: __("Test and save"),
    primary_action(values) {
      frappe.dom.freeze(__("Opening the SFTP session…"));
      frm.call("configure_settlement_pull", values).then(
        (r) => {
          frappe.dom.unfreeze();
          dialog.hide();
          frappe.show_alert({ message: __("Settlement pull configured"), indicator: "green" });
          // The server wrote the link without touching `modified`, so adopting it here keeps the
          // form savable and re-renders the panel without a reload that would throw away whatever
          // else the operator was editing.
          frm.doc.ddh_connection = (r.message || {}).connection;
          frm.refresh();
        },
        // Rejection only, never the handler above: nothing was written, so the dialog stays open
        // with the values intact and the server's message — which names the host it tried — is
        // already on screen.
        () => frappe.dom.unfreeze()
      );
    },
  });
  dialog.show();
}

function show_jrfi_result(result) {
  if (!result) return;

  if (result.already_imported) {
    frappe.msgprint({
      title: __("Already imported"),
      message: __("This wire was already imported as {0}.", [result.payout]),
      indicator: "blue",
    });
  } else {
    frappe.msgprint({
      title: __("JRFI imported"),
      message: __("Payout {0} created — {1} items, {2} matched, {3} unmatched.", [
        result.payout,
        result.items,
        result.matched,
        result.unmatched,
      ]),
      indicator: "green",
    });
  }

  frappe.set_route("Form", "Payout", result.payout);
}

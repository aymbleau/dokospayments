(() => {
  // ../payments/payments/public/js/sumup.js
  frappe.provide("payments.sumup");
  payments.sumup = {
    is_sumup_enabled: function() {
      return frappe.db.get_single_value("Sumup Settings", "enabled").then((r) => Boolean(r));
    },
    open_sumup_app: async function({ total, currency, title, mobile_no, email, reference_name, reference_doctype }) {
      const url = await frappe.call({
        method: "payments.payment_gateways.doctype.sumup_settings.sumup_settings.get_sumup_app_link",
        args: {
          total,
          currency,
          title,
          reference_name,
          reference_doctype,
          mobile_no,
          email
        }
      });
      window.location = url.message.payment_app_url;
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
  };

  // ../payments/payments/public/js/floating_button/floating_button.js
  frappe.provide("frappe.ui");
  frappe.ui.FloatingButton = class FloatingButton {
    constructor(id, className = "") {
      if (!id) {
        throw new Error("FloatingButton: ID is required");
      }
      this.id = id;
      this.className = className;
      this.make();
    }
    make() {
      var _a;
      (_a = document.getElementById(this.id)) == null ? void 0 : _a.remove();
      this.btn = $(document.body).append(`
			<button class="btn btn-lg btn-fab shadow-sm ${this.className}" id="${this.id}"></button>
			<style>
				body .btn.btn-fab {
					height: auto;
					width: auto;
					position: fixed;
					bottom: 1rem;
					left: 50%;
					z-index: 100;
					border-radius: 999px;
					display: flex;
					align-items: center;
					justify-content: center;
					gap: 0.5rem;
					transform: translateX(-50%);
					background-color: var(--black-overlay-900);
					color: var(--white);
				}
				.btn.btn-fab .icon {
					margin-left: -0.5rem;
				}
			</style>
		`).find(".btn-fab");
      this.btn.hide();
    }
    on(eventName, callback) {
      this.btn.on(eventName, callback);
      return this;
    }
    set({ label, icon }) {
      this.btn.empty();
      if (icon) {
        this.btn.append(frappe.utils.icon(icon, "lg"));
      }
      this.btn.append($("<span>").text(label));
      return this;
    }
    show() {
      this.btn.show();
      return this;
    }
    hide() {
      this.btn.attr("style", "display:none!important;");
      return this;
    }
  };
  var floating_button_default = frappe.ui.FloatingButton;

  // ../payments/payments/public/js/floating_button/sumup_button.js
  frappe.provide("payments.ui");
  payments.ui.SumUpButton = class SumUpButton extends floating_button_default {
    constructor({
      total,
      currency,
      title,
      mobile_no,
      email,
      reference_name,
      reference_doctype
    }) {
      super("SumUpButton", "sumup-button");
      this.total = total;
      this.currency = currency;
      this.title = title;
      this.mobile_no = mobile_no;
      this.email = email;
      this.reference_name = reference_name;
      this.reference_doctype = reference_doctype;
      this._listen_btn_click();
      this.update();
    }
    _listen_btn_click() {
      this.on("click", () => {
        payments.sumup.open_sumup_app({
          total: this.total,
          currency: this.currency,
          title: this.title,
          mobile_no: this.mobile_no,
          email: this.email,
          reference_name: this.reference_name,
          reference_doctype: this.reference_doctype
        });
      });
    }
    update() {
      this.set({ label: __("Pay with SumUp") });
      this.show();
    }
  };
  var sumup_button_default = payments.ui.SumUpButton;
})();
//# sourceMappingURL=payments.bundle.OVLYF5KL.js.map

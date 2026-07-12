// Copyright (c) 2024, Frappe Technologies and contributors
// For license information, please see license.txt

frappe.ui.form.on("HelloAsso Settings", {
  refresh(frm) {
    frm.trigger("show_headline");
    payments.render_gateway_setup_section(frm);
    frm.trigger("show_webhook_buttons");
  },

  show_webhook_buttons(frm) {
    if (frm.is_new()) return;

    frm.add_custom_button(
      __("Register Webhook"),
      () =>
        frm.call({
          doc: frm.doc,
          method: "register_webhook",
          freeze: true,
          freeze_message: __("Registering the webhook with HelloAsso..."),
          callback: () => frm.reload_doc(),
        }),
      __("Notifications")
    );

    if (frm.doc.webhook_signature_key) {
      frm.add_custom_button(
        __("Remove Webhook"),
        () =>
          frappe.confirm(
            __(
              "HelloAsso will stop notifying this site of payments. Continue?"
            ),
            () =>
              frm.call({
                doc: frm.doc,
                method: "delete_webhook",
                freeze: true,
                callback: () => frm.reload_doc(),
              })
          ),
        __("Notifications")
      );
    }
  },

  show_headline(frm) {
    frm.dashboard.clear_headline();
    frm.dashboard.set_headline(`
      <img src="https://api.helloasso.com/v5/img/logo-ha.svg" alt="" style="padding: 0.2rem; height: 2.25rem;"/>
      <span style="font-size: 1rem; font-weight: 500;">HelloAsso</span>
      <div>
        HelloAsso aide les associations à collecter des paiements en ligne et propose ses services gratuitement.<br>
        Elle prend à sa charge tous les frais de transaction pour que vous puissiez bénéficier de la totalité des sommes versées par vos publics, sans frais.<br>
        Les contributions volontaires laissées par ces derniers sont leur unique source de revenus.
      </div>
    `);
    frm.dashboard.set_headline(
      `
      <p>
        Attention, prenez garde à bien confirmer que votre association est vérifiée par HelloAsso avant de configurer l'intégration des paiements HelloAsso. L'Autorité de Contrôle Prudentiel et de Résolution demande à HelloAsso de collecter et d'analyser différentes informations afin de se prémunir contre les risques de fraudes, de blanchiment d’argent et de financement d’activités terroristes.
      </p>
      <p>
        <ul>
          <li><a href="https://www.helloasso.com/Redirect.aspx?ref=helloasso-admin&amp;type=authentification">
              Vérifier l'état de vérification de votre compte association</a></li>
          <li><a href="https://centredaide.helloasso.com/association?thematic=verification-de-mon-compte-association">
              Voir l'aide liée à la vérification de votre association dans le Centre d'Aide HelloAsso</a></li>
          <li><a href="https://centredaide.helloasso.com/association?question=qu-est-ce-que-la-verification-chez-helloasso">
              En savoir plus sur cette vérification réglementaire</a></li>
        </ul>
      </p>
    `,
      "red"
    );
  },
});

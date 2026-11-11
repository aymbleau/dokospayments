from . import __version__ as app_version

app_name = "payments"
app_title = "Payments"
app_publisher = "Frappe Technologies"
app_description = "Payments app for frappe"
app_email = "hello@frappe.io"
app_license = "MIT"

add_to_apps_screen = [
	{
		"name": app_name,
		"logo": "/assets/payments/images/payments_logo.svg",
		"title": app_title,
		"route": "/app/payments",
	}
]

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
app_include_css = "payments.bundle.css"
app_include_js = "payments.bundle.js"

# include js, css files in header of web template
# web_include_css = "/assets/pay/css/pay.css"
# web_include_js = "/assets/pay/js/pay.js"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "pay/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in doctype views
doctype_js = {
	"Payment Request": "public/js/payment_request.js",
	"Sales Invoice": "public/js/sales_invoice.js",
	"Payment Entry": "public/js/payment_entry.js",
}
# doctype_list_js = {"doctype" : "public/js/doctype_list.js"}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Home Pages
# ----------

# application home page (will override Website Settings)
# home_page = "login"

# website user home page (by Role)
# role_home_page = {
# 	"Role": "home_page"
# }

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# Jinja
# ----------

# add methods and filters to jinja environment
# The payment result pages take their "Continue" target from a query parameter, so it must be
# sanitised before it reaches an href. See payments.utils.utils.safe_redirect_url.
jinja = {
	"methods": ["payments.utils.utils.safe_redirect_url"],
}

# Installation
# ------------

before_install = "payments.utils.before_install"
after_install = "payments.utils.utils.make_custom_fields"

after_migrate = "payments.utils.utils.after_migrate"

# Fired when ANY app is installed on a site that already has payments. ERPNext is optional and may
# be installed after payments (this is exactly what CI does), in which case payments' ERPNext-facing
# custom fields were skipped at install time and must be created now.
after_app_install = "payments.utils.utils.after_app_install"

# Uninstallation
# ------------

before_uninstall = "payments.utils.delete_custom_fields"

# Fired when ANY app is uninstalled. Dokos Data Hub owns the doctype behind Lyra Settings'
# ddh_connection field, so that field has to go with it.
after_app_uninstall = "payments.utils.utils.after_app_uninstall"
# after_uninstall = "pay.uninstall.after_uninstall"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "pay.notifications.get_notification_config"

# Permissions
# -----------
# Permissions evaluated in scripted ways

# permission_query_conditions = {
# 	"Event": "frappe.desk.doctype.event.event.get_permission_query_conditions",
# }
#
# has_permission = {
# 	"Event": "frappe.desk.doctype.event.event.has_permission",
# }

# DocType Class
# ---------------
# Extend standard doctype classes

extend_doctype_class = {"Web Form": "payments.overrides.payment_webform.PaymentWebForm"}

webhooks_handler = {
	"Stripe": "payments.payment_gateways.doctype.stripe_settings.stripe_settings.handle_webhooks",
	"GoCardless": "payments.payment_gateways.doctype.gocardless_settings.gocardless_settings.handle_webhooks",
	"Stancer": "payments.payment_gateways.doctype.stancer_settings.stancer_settings.handle_webhooks",
}

# Document Events
# ---------------
# Hook on document methods and events

# doc_events = {
# 	"*": {
# 		"on_update": "method",
# 		"on_cancel": "method",
# 		"on_trash": "method"
# 	}
# }

# Scheduled Tasks
# ---------------

scheduler_events = {
	"all": [
		"payments.payment_gateways.doctype.razorpay_settings.razorpay_settings.capture_payment",
	],
	"cron": {
		# v2 reconciler: re-query non-terminal Payment Session Logs that are due (no-op until a
		# gateway is migrated to the v2 controller flow).
		"*/5 * * * *": [
			"payments.reconcile.poll_pending_sessions",
			"payments.reconcile.retry_failed_bookings",
		],
	},
	"hourly": ["payments.reconcile.sweep_stale_sessions"],
	"daily": [
		"payments.utils.utils.update_payment_requests_statuses",
		"payments.utils.utils.alert_on_stale_immediate_payments",
		"payments.payouts.ingest_payouts",
	],
}

# v2 payment controllers: maps a "<Gateway> Settings" doctype to its PaymentController subclass. A
# gateway becomes v2 (is_v2_gateway → True) by adding an entry here.
# @dokos: PSP payouts (announced date, net of fees) as a cash flow forecast source
cash_flow_forecast_providers = ["payments.payments.cash_flow.get_providers"]

payment_v2_controllers = {
	"Stripe Settings": "payments.payment_gateways.doctype.stripe_settings.stripe_controller.StripeController",
	"Stancer Settings": "payments.payment_gateways.doctype.stancer_settings.stancer_controller.StancerController",
	"Braintree Settings": "payments.payment_gateways.doctype.braintree_settings.braintree_controller.BraintreeController",
	"GoCardless Settings": "payments.payment_gateways.doctype.gocardless_settings.gocardless_controller.GoCardlessController",
	"PayPal Settings": "payments.payment_gateways.doctype.paypal_settings.paypal_controller.PayPalController",
	"HelloAsso Settings": "payments.payment_gateways.doctype.helloasso_settings.helloasso_controller.HelloAssoController",
	"Lyra Settings": "payments.payment_gateways.doctype.lyra_settings.lyra_controller.LyraController",
}

# Testing
# -------

# Overriding Methods
# ------------------------------
#
# override_whitelisted_methods = {
# 	"frappe.website.doctype.web_form.web_form.accept": "payments.overrides.payment_webform.accept"
# }
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
override_doctype_dashboards = {"Customer": "payments.overrides.customer_dashboard.get_dashboard_data"}

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]


# User Data Protection
# --------------------

# user_data_fields = [
# 	{
# 		"doctype": "{doctype_1}",
# 		"filter_by": "{filter_by}",
# 		"redact_fields": ["{field_1}", "{field_2}"],
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_2}",
# 		"filter_by": "{filter_by}",
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_3}",
# 		"strict": False,
# 	},
# 	{
# 		"doctype": "{doctype_4}"
# 	}
# ]

# Authentication and authorization
# --------------------------------

# auth_hooks = [
# 	"pay.auth.validate"
# ]

# log doctype cleanups to automatically add in log settings
default_log_clearing_doctypes = {
	# Both implement `clear_old_logs`, which is what keeps this from purging by age alone: a session
	# whose outcome is still unknown, one that has been escalated, and one that carries money (Paid /
	# refunded — a dispute can land 120+ days later) are never cleared. See PaymentSessionLog.
	"Payment Session Log": 180,
	"Payment Webhook Log": 90,
	# Deprecated: superseded by Payment Session Log. Kept only for gateways still on the v1 flow.
	"Payment Session": 180,
}

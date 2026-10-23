# Copyright (c) 2026, Dokos SAS and Contributors
# License: GNU General Public License v3. See license.txt

"""Shared harness for the Microcks-backed payment integration tests.

These tests drive **real HTTP** from each v2 gateway controller to a Microcks mock server seeded with
the OpenAPI specs under ``payments/tests/mocks``. The controllers are pointed at Microcks by the
``microcks_url`` site_config seam (:mod:`payments._microcks`), so nothing here patches a transport —
the whole stack from ``PaymentController.initiate`` down through the vendor SDK to ``requests`` and
back through response mapping into the ``Payment Session Log`` state machine runs for real.

Unlike the unit tests (which inject ``settings=MagicMock()`` and assert on ``call_args``), these catch
auth-flow, header, URL-assembly, serialization and status-mapping regressions that a mock at the
method boundary cannot see.

The suite **skips cleanly** when ``microcks_url`` is not configured or the mock server is unreachable,
so it is inert in environments without Microcks. To run it locally:

    payments/tests/mocks/microcks-up.sh
    bench --site <site> set-config microcks_url http://localhost:8585
    bench --site <site> run-tests --app payments --module payments.tests.integration.test_checkout_e2e
"""

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import patch
from urllib.parse import quote

import frappe
import stripe
from frappe.tests import IntegrationTestCase

from payments.utils.utils import make_custom_fields

try:
	import requests
except ImportError:  # pragma: no cover - requests is a hard dep in practice
	requests = None

COMPANY = "_Test Company"
CUSTOMER = "_Test Customer"
ITEM = "_Test Item"

# A 32-byte hex secret: Stancer's compute() does bytes.fromhex(secret), so this cannot be a
# "whsec_"-style opaque string like the others.
STANCER_WEBHOOK_SECRET = "a" * 64

STRIPE_WEBHOOK_SECRET = "whsec_test_stripe"
GOCARDLESS_WEBHOOK_SECRET = "gc_whsec_test"
HELLOASSO_WEBHOOK_SECRET = "ha_whsec_test"

# Unlike every other gateway here, Lyra has no separate webhook secret: the IPN is signed with the REST
# API password itself (LyraSettings.get_api_password()), so one constant serves both the settings doc
# and the signer.
LYRA_SHOP_PASSWORD = "lyra_test_password_mock"

HELLOASSO_SLUG = "mock-org"

# A second HelloAsso gateway with **no** webhook signing key — the case the trust model exists for.
# HelloAsso only issues signing keys to *partner* accounts, so an ordinary association account has
# nothing to verify a signature against. Events from this gateway take the `unverified` path: the body
# identifies the session and nothing more, and the state is re-fetched from the API.
HELLOASSO_KEYLESS_GATEWAY = "HelloAsso-mock_keyless"
HELLOASSO_KEYLESS_MOP = "_Test MoP HelloAssoKeyless"


# Per-gateway fixtures. `gateway` is the Payment Gateway name each settings doc creates on save; the
# `*_ref` ids are what the mock specs dispatch on (see payments/tests/mocks/*-mock.yaml). The
# capability flags let one test body run across every gateway and skip the cells that do not apply,
# rather than silently omitting them.
GATEWAY_FIXTURES = {
	"Stripe": {
		"gateway": "Stripe-mock",
		"ok_ref": "cs_ok",
		"failed_ref": "cs_failed",
		"pending_ref": "cs_pending",
		"webhooks": True,
		"can_sign": True,
		"redirect_return": True,
		"payouts": True,
		"mandate": False,
		"sync_sale": False,
	},
	"Stancer": {
		"gateway": "Stancer-mock",
		"ok_ref": "pi_ok",
		"failed_ref": "pi_failed",
		"pending_ref": "pi_pending",
		"webhooks": True,
		"can_sign": True,
		"redirect_return": True,
		"payouts": False,  # sync_payouts not implemented yet (MR4)
		"mandate": False,
		"sync_sale": False,
	},
	"Braintree": {
		"gateway": "Braintree-mock",
		"ok_ref": "bt_ok",
		"failed_ref": "bt_failed",
		"pending_ref": "bt_pending",
		"webhooks": False,  # HAS_WEBHOOKS = False
		"can_sign": False,
		"redirect_return": False,  # settles synchronously via process_sale
		"payouts": False,  # no payout API in the SDK
		"mandate": False,
		"sync_sale": True,
	},
	"GoCardless": {
		"gateway": "GoCardless-mock",
		"ok_ref": "PM_ok",
		"failed_ref": "PM_failed",
		"pending_ref": "PM_pending",
		"webhooks": True,
		"can_sign": True,
		"redirect_return": False,  # returns to its own gocardless_return endpoint
		"payouts": False,  # sync_payouts not implemented yet (MR4)
		"mandate": True,
		"sync_sale": False,
	},
	"PayPal": {
		"gateway": "PayPal",  # PayPal Settings is a Single doctype
		"ok_ref": "ORD_ok",
		"failed_ref": "ORD_failed",
		"pending_ref": "ORD_pending",
		"webhooks": True,
		"can_sign": True,  # but verification is a *remote* call; see the README
		"redirect_return": True,
		"payouts": True,
		"mandate": True,
		"sync_sale": False,
	},
	"HelloAsso": {
		"gateway": "HelloAsso-mock",
		"ok_ref": "ci_ok",
		"failed_ref": "ci_failed",
		"pending_ref": "ci_pending",
		"refunded_ref": "ci_refunded",
		"webhooks": True,
		"can_sign": True,  # only for a *partner* account; a keyless one takes the unverified path
		"redirect_return": True,
		"payouts": False,
		"mandate": False,
		"sync_sale": False,
	},
	"Lyra": {
		"gateway": "Lyra-mock",
		"ok_ref": "ord_ok",
		"failed_ref": "ord_failed",
		"pending_ref": "ord_pending",
		"webhooks": True,
		"can_sign": True,
		"redirect_return": True,
		"payouts": False,  # the JRFI is an uploaded file (import_jrfi); no sync_payouts on the controller
		"mandate": False,
		"sync_sale": False,
	},
}


def _restore_host_name(previous):
	if previous:
		frappe.local.conf.host_name = previous
	else:
		frappe.local.conf.pop("host_name", None)


def microcks_reachable() -> bool:
	"""True when a Microcks server is configured and answering."""
	url = frappe.conf.get("microcks_url")
	if not url or not requests:
		return False
	try:
		return requests.get(f"{url.rstrip('/')}/api/keycloak/config", timeout=3).ok
	except Exception:
		return False


class MicrocksPaymentTestCase(IntegrationTestCase):
	"""Base for the gateway integration tests: skips without Microcks, seeds gateways + master data."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not microcks_reachable():
			raise cls.skipTest(
				cls,
				"microcks_url is not configured or the Microcks mock server is unreachable; "
				"run payments/tests/mocks/microcks-up.sh and set-config microcks_url to enable "
				"these tests.",
			)

		# stripe.api_base is a module-global. configure_stripe re-pins it before every use, but a
		# *unit* test running later in the same process would otherwise inherit the Microcks value.
		cls.addClassCleanup(setattr, stripe, "api_base", stripe.api_base)

		# Stancer refuses to take a return URL that is not HTTPS, and it is right to: the payer is
		# sent back to it carrying the session's correlation id. A real deployment is therefore always
		# HTTPS, and the harness has to present the site as one — get_url() reads conf.host_name. This
		# is configuration, not a mock: the URL still has to survive Stancer's own validation.
		previous_host = frappe.local.conf.get("host_name")
		frappe.local.conf.host_name = "https://payments.test"
		cls.addClassCleanup(_restore_host_name, previous_host)

		make_custom_fields()
		cls._purge()
		cls._purge_mock_payment_entries()
		cls._seed_accounts()
		cls._seed_gateways()
		cls._seed_modes_of_payment()
		frappe.db.commit()  # nosemgrep - the gateways must outlive each test's rollback
		cls.addClassCleanup(cls._purge_committed)

	# Accounting documents a test can bring into existence — some directly (Sales Invoice, Payment
	# Request), some only indirectly, created by the code under test (a Payment Entry from on_paid, a
	# Journal Entry from a payout booking). Listed dependants-first, which is the order they unwind in.
	_ACCOUNTING_DOCTYPES = (
		"Journal Entry",
		"Payment Entry",
		"Payment Request",
		"Sales Invoice",
	)

	def setUp(self):
		super().setUp()
		# Snapshot what already exists. Teardown removes only what appeared during the test — a
		# blanket delete would take the shared ERPNext test records with it, and the documents we most
		# need to clean up (Payment Entry, Journal Entry) are created by the code, not by us, so
		# tracking them at the call site is not an option.
		self._preexisting = {
			doctype: set(frappe.get_all(doctype, pluck="name"))
			for doctype in self._ACCOUNTING_DOCTYPES
			if frappe.db.table_exists(doctype)
		}

	def tearDown(self):
		frappe.db.rollback()
		# The ingress commits the raw webhook body before processing it (durability), the portal
		# commits on a GET, and PaymentRequest.set_as_paid commits too — so a plain rollback does not
		# undo a test. Clear up explicitly instead.
		for doctype in self._ACCOUNTING_DOCTYPES:
			if not frappe.db.table_exists(doctype):
				continue
			before = self._preexisting.get(doctype, set())
			for name in frappe.get_all(doctype, pluck="name"):
				if name not in before:
					self._retire(doctype, name)

		# The payments-owned logs are ours alone, so they can simply be truncated.
		for doctype in (
			"Payout Item",
			"Payout",
			"Payment Webhook Log",
			"Payment Reconciliation Issue",
			"Payment Session Log Line",
			"Payment Session Log",
		):
			if frappe.db.table_exists(doctype):
				frappe.db.delete(doctype)
		frappe.db.commit()  # nosemgrep - mirrors the commits the code under test performs
		super().tearDown()

	# ------------------------------------------------------------------ helpers

	@contextmanager
	def enqueue_inline(self):
		"""Run the job `webhooks.handle` enqueues, instead of pushing it to RQ.

		`handle` calls frappe.enqueue with the default is_async=True and enqueue_after_commit=True.
		In frappe's background_jobs, `call_directly = now or (not is_async and not frappe.in_test)` —
		so is_async=True means the job is NOT run inline even under `frappe.in_test`, and
		enqueue_after_commit defers it onto db.after_commit and pushes it to a real queue. Without
		this the job would silently never run and every webhook test would pass vacuously.

		Patching `enqueue` (rather than calling `webhooks.process` by hand) keeps the whole ingress —
		persist, verify, bucket, dedup, enqueue — genuinely end to end, and lets a test assert that
		a duplicate event was *not* enqueued a second time.
		"""
		import payments.webhooks

		calls = []
		real_enqueue = frappe.enqueue

		def _run(method, **kwargs):
			# `payments.webhooks.frappe` *is* the frappe module, so this patch sees every enqueue made
			# anywhere under the call — and settling a payment enqueues plenty (notifications, and so
			# on). Only the ingress's own job belongs to us: hand the rest back to the real enqueue,
			# both so they behave normally and so `calls` counts what the test thinks it counts.
			if method != "payments.webhooks.process":
				return real_enqueue(method, **kwargs)

			for key in (
				"queue",
				"enqueue_after_commit",
				"timeout",
				"job_id",
				"job_name",
				"at_front",
				"now",
				"is_async",
			):
				kwargs.pop(key, None)
			calls.append(kwargs)
			return frappe.call(method, **kwargs)

		with patch.object(payments.webhooks.frappe, "enqueue", side_effect=_run):
			yield calls

	def post_webhook(self, gateway: str, body: bytes, headers: dict):
		"""POST a webhook through the real ingress, exactly as a gateway would.

		`frappe.local.request` is put back afterwards. `set_request` installs a request object and
		never takes it away, and a stray one outlives the test: code elsewhere branches on whether it
		is inside an HTTP request, so leaving one behind quietly changes how *other* suites behave.
		"""
		from frappe.utils import set_request

		import payments.webhooks

		previous_request = getattr(frappe.local, "request", None)
		try:
			set_request(
				method="POST",
				path="/api/method/payments.webhooks.handle",
				query_string=f"gateway={quote(gateway)}",
				data=body,
				headers=list(headers.items()),
			)
			with self.enqueue_inline() as calls:
				result = payments.webhooks.handle(gateway=gateway)
			return result, calls
		finally:
			frappe.local.request = previous_request

	def make_payment_request(self, gateway: str, mode_of_payment: str, amount: float = 100.0):
		"""A submitted Payment Request against a submitted Sales Invoice — the real reference doc.

		Deliberately not a test-only stub: `PaymentRequest.get_tx_data` is what the portal's v2 fork
		gates on, and `on_payment_authorized` -> `set_as_paid` -> `create_payment_entry` is the actual
		bridge `PaymentController.on_paid` takes. A fake reference document would exercise a path
		nothing in production uses.

		A *fresh* one per test: `PaymentSessionLog._block_if_already_paid` keys on the reference, and
		the rows survive the commits above.
		"""
		invoice = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"company": COMPANY,
				"customer": CUSTOMER,
				"currency": "EUR",
				"conversion_rate": 1,
				"debit_to": self.receivable_account,
				"items": [
					{
						"item_code": ITEM,
						"qty": 1,
						"rate": amount,
						"income_account": self.income_account,
						"cost_center": self.cost_center,
					}
				],
			}
		)
		invoice.flags.ignore_permissions = True
		invoice.insert()
		invoice.submit()

		payment_request = frappe.get_doc(
			{
				"doctype": "Payment Request",
				"payment_request_type": "Inward",
				"transaction_date": frappe.utils.nowdate(),
				"reference_doctype": "Sales Invoice",
				"reference_name": invoice.name,
				"party_type": "Customer",
				"party": CUSTOMER,
				"grand_total": amount,
				"currency": "EUR",
				"payment_gateway": gateway,
				"mode_of_payment": mode_of_payment,
				"email_to": "payer@example.test",
				# The field defaults to 1 whatever the reference is (its `depends_on` only hides it),
				# and ERPNext's own make_payment_request() factory is what normally sets it correctly.
				# Left at the default, set_as_paid would try to map our Sales Invoice as a Sales Order.
				"make_sales_invoice": 0,
			}
		)
		payment_request.flags.ignore_permissions = True
		payment_request.insert()
		payment_request.submit()

		# Reload rather than hand back the in-memory doc. Every production caller that triggers an
		# automatic payment reloads it first (see SubscriptionPaymentRequestGenerator), so `Date`
		# fields come back as `datetime.date` instead of the strings set above. Returning the
		# in-memory doc hid a TypeError in the GoCardless charge-date comparison for months.
		return frappe.get_doc("Payment Request", payment_request.name)

	def initiate(self, gateway_key: str, payment_request=None):
		"""Run the real `PaymentController.initiate` for a gateway and return (controller, psl)."""
		fixture = GATEWAY_FIXTURES[gateway_key]
		return self.initiate_gateway(
			fixture["gateway"], self.mode_of_payment(gateway_key), payment_request=payment_request
		)

	def initiate_gateway(self, gateway: str, mode_of_payment: str, payment_request=None):
		"""As `initiate`, but for a gateway addressed by name — e.g. the keyless HelloAsso twin,
		which is deliberately not in GATEWAY_FIXTURES because it exists only for the trust model."""
		from payments.controllers import PaymentController

		payment_request = payment_request or self.make_payment_request(gateway, mode_of_payment)
		tx_data = payment_request.get_tx_data()
		tx_data.mode_of_payment = mode_of_payment

		controller, psl_name = PaymentController.initiate(tx_data, gateway)
		return controller, frappe.get_doc("Payment Session Log", psl_name)

	@staticmethod
	def mode_of_payment(gateway_key: str) -> str:
		return f"_Test MoP {gateway_key}"

	def payment_entry_count(self, psl) -> int:
		"""Submitted Payment Entries booked against this session's underlying document.

		Deliberately *not* a count on ``reference_no``: the mocks are static, so every HelloAsso
		session gets handed back the same checkout-intent id, and counting by the gateway's reference
		would pool unrelated sessions together. The invariant we actually care about is per-document —
		one payment, one Payment Entry — so count it there.
		"""
		reference = frappe.get_doc(psl.reference_doctype, psl.reference_docname)
		# Go through the query builder rather than frappe.get_all: `Payment Entry Reference` is a child
		# table, and the ORM will not query one without being told its parent — it quietly answers 0,
		# which would make this assertion pass for exactly the wrong reason.
		row = frappe.qb.DocType("Payment Entry Reference")
		parents = (
			frappe.qb.from_(row)
			.select(row.parent)
			.where(
				(row.parenttype == "Payment Entry")
				& (row.reference_doctype == reference.reference_doctype)
				& (row.reference_name == reference.reference_name)
				& (row.docstatus == 1)
			)
		).run(pluck=True)
		return len(set(parents))

	# ------------------------------------------------------------------ seeding

	@classmethod
	def _seed_accounts(cls):
		from erpnext.accounts.doctype.account.test_account import create_account

		cls.cost_center = frappe.db.get_value("Company", COMPANY, "cost_center")
		# The company's own receivable account: any "Receivable" leaf can be in another currency
		# (erpnext's test records add "Advance Received USD"), which a EUR invoice refuses.
		cls.receivable_account = frappe.get_cached_value("Company", COMPANY, "default_receivable_account")
		cls.income_account = frappe.db.get_value(
			"Account", {"company": COMPANY, "account_type": "Income Account", "is_group": 0}, "name"
		)
		parent = frappe.db.get_value(
			"Account", {"company": COMPANY, "root_type": "Asset", "is_group": 1}, "name"
		)
		expense_parent = frappe.db.get_value(
			"Account", {"company": COMPANY, "root_type": "Expense", "is_group": 1}, "name"
		)

		# The clearing account is what makes fees-at-payout work: the Payment Entry credits it gross,
		# and the payout's Journal Entry debits it back to zero.
		cls.clearing_account = create_account(
			account_name="_Test Gateway Clearing",
			parent_account=parent,
			company=COMPANY,
			account_type="Bank",
		)
		cls.fee_account = create_account(
			account_name="_Test Gateway Fees", parent_account=expense_parent, company=COMPANY
		)
		cls.tax_account = create_account(
			account_name="_Test Gateway Fee Tax", parent_account=expense_parent, company=COMPANY
		)

	@classmethod
	def _seed_gateways(cls):
		"""Create one settings doc per gateway; each creates its own Payment Gateway on save.

		Credentials are dummy: the Microcks seam supplies the base URL, so a real handshake still runs
		against the mock. Braintree gets a second gateway (`mock_fail`) because its merchant_id is in
		the URL path — the only way to make Microcks dispatch a *declined* sale.
		"""
		cls._insert(
			"Stripe Settings",
			{
				"gateway_name": "mock",
				"publishable_key": "pk_test_mock",
				"secret_key": "sk_test_mock",
				"webhook_secret_key": STRIPE_WEBHOOK_SECRET,
			},
		)
		cls._insert(
			"Stancer Settings",
			{
				"gateway_name": "mock",
				"public_key": "pprod_mock",
				"private_key": "sprod_mock",
				"webhook_secret_key": STANCER_WEBHOOK_SECRET,
				"card": 1,  # validate() throws without at least one payment method
			},
		)
		for name, merchant in (("mock", "mock_ok"), ("mock_fail", "mock_fail")):
			cls._insert(
				"Braintree Settings",
				{
					"gateway_name": name,
					"merchant_id": merchant,
					"public_key": "pk_mock",
					"private_key": "sk_mock",
					"use_sandbox": 1,
				},
			)
		cls._insert(
			"GoCardless Settings",
			{
				"gateway_name": "mock",
				"access_token": "gc_test_mock",
				"webhooks_secret": GOCARDLESS_WEBHOOK_SECRET,
				"use_sandbox": 1,
			},
		)
		cls._insert(
			"HelloAsso Settings",
			{
				"gateway_name": "mock",
				"client_id": "ha_client_mock",
				"client_secret": "ha_secret_mock",
				"organization_slug": HELLOASSO_SLUG,
				"webhook_signature_key": HELLOASSO_WEBHOOK_SECRET,
				"use_sandbox": 1,
			},
		)
		# The keyless twin: same organisation, no signing key. This is what an ordinary (non-partner)
		# HelloAsso account looks like, and the only gateway that can reach the `unverified` bucket.
		cls._insert(
			"HelloAsso Settings",
			{
				"gateway_name": "mock_keyless",
				"client_id": "ha_client_mock",
				"client_secret": "ha_secret_mock",
				"organization_slug": HELLOASSO_SLUG,
				"use_sandbox": 1,
			},
		)
		cls._insert(
			"Lyra Settings",
			{
				"gateway_name": "mock",
				"shop_id": "12345678",
				"mode": "Test",
				"test_password": LYRA_SHOP_PASSWORD,
			},
		)

		# PayPal Settings is a Single. Its validate() calls the live credentials check unless
		# ignore_mandatory is set, so set it — the mock has no NVP endpoint.
		paypal = frappe.get_single("PayPal Settings")
		paypal.update(
			{
				"paypal_sandbox": 1,
				"client_id": "pp_client_mock",
				"client_secret": "pp_secret_mock",
				"webhook_id": "WH_mock",
			}
		)
		paypal.flags.ignore_mandatory = True
		paypal.flags.ignore_permissions = True
		paypal.save()
		# create_payment_gateway() only ever creates. A site that already had the PayPal row from
		# before the gateway_settings fix (see patches/v2_0/fix_paypal_gateway_settings.py) still
		# carries a NULL there, which would make is_v2_gateway() answer False for PayPal.
		frappe.db.set_value("Payment Gateway", "PayPal", "gateway_settings", "PayPal Settings")

	@classmethod
	def _insert(cls, doctype: str, values: dict):
		"""Create the settings doc, or re-save it if a previous run left one behind.

		Re-saving rather than skipping matters: it is each settings doc's ``on_update`` that creates
		the ``Payment Gateway`` row the controllers resolve through. Some of these gateways commit
		partway through setup (HelloAsso mints an OAuth token via a Connected App), so a crashed run
		can leave the settings doc behind *without* its gateway — and a seeder that skipped on
		"already exists" would then hand every test a gateway that does not resolve.
		"""
		name = values.get("gateway_name")
		if name and frappe.db.exists(doctype, name):
			doc = frappe.get_doc(doctype, name)
			doc.update(values)
		else:
			doc = frappe.get_doc({"doctype": doctype, **values})
		doc.flags.ignore_mandatory = True
		doc.flags.ignore_permissions = True
		doc.save()

	@classmethod
	def _seed_modes_of_payment(cls):
		"""One Mode of Payment per gateway, each carrying the accounts the payout booking resolves."""
		modes = {f"_Test MoP {key}": fx["gateway"] for key, fx in GATEWAY_FIXTURES.items()}
		modes[HELLOASSO_KEYLESS_MOP] = HELLOASSO_KEYLESS_GATEWAY
		for name, gateway in modes.items():
			if not frappe.db.exists("Mode of Payment", name):
				frappe.get_doc(
					{
						"doctype": "Mode of Payment",
						"mode_of_payment": name,
						"type": "Bank",
						"accounts": [
							{
								"company": COMPANY,
								"default_account": cls.clearing_account,
								"clearing_account": cls.clearing_account,
								"fee_account": cls.fee_account,
								"tax_account": cls.tax_account,
								"fee_tax_rate": 20.0,
								"payment_gateway": gateway,
							}
						],
					}
				).insert(ignore_permissions=True)

	# ------------------------------------------------------------------ cleanup

	@classmethod
	def _purge_mock_payment_entries(cls):
		"""Delete Payment Entries booked against a *mock* gateway reference.

		The mocks are static: every Stripe session comes back as ``cs_ok``, every HelloAsso checkout as
		the same intent id, and so on. ERPNext's ``set_as_paid`` deduplicates on
		``Payment Entry.reference_no``, so a Payment Entry left behind by an earlier (or crashed) run
		is indistinguishable from this run's — it gets *reused*, no new entry is created, and the
		session ends up linked to a stale document. Teardown keeps a healthy run clean; this is what
		makes a run after an unhealthy one clean too.
		"""
		references = set()
		for fixture in GATEWAY_FIXTURES.values():
			references.update(
				fixture[key] for key in ("ok_ref", "failed_ref", "pending_ref") if fixture.get(key)
			)
		# The id the HelloAsso mock hands back at initiation (helloasso-mock.yaml).
		references.add("424242")

		for name in frappe.get_all(
			"Payment Entry",
			filters={"reference_no": ("in", list(references)), "docstatus": 1},
			pluck="name",
		):
			cls._retire("Payment Entry", name)

	@classmethod
	def _purge(cls):
		for doctype in (
			"Payout Item",
			"Payout",
			"Payment Webhook Log",
			"Payment Reconciliation Issue",
			"Payment Session Log Line",
			"Payment Session Log",
		):
			if frappe.db.table_exists(doctype):
				frappe.db.delete(doctype)

	@classmethod
	def _purge_committed(cls):
		cls._purge()
		frappe.db.commit()  # nosemgrep - class-level teardown of committed fixtures

	@staticmethod
	def _retire(doctype: str, name: str):
		"""Cancel an accounting document this test created. Deliberately does **not** delete it.

		Two reasons, and the second one bites hard.

		Dokos *seals* accounting documents: a submitted Payment Entry or Sales Invoice can never be
		deleted (`delete_doc` throws "Sealed documents cannot be deleted"). So deletion is not on the
		table for most of them anyway.

		And where deletion *is* allowed — a Payment Request — it is actively harmful. `delete_doc`
		calls `revert_series_if_last`, which rolls the naming-series counter back when you delete the
		most recent document in it. The next Payment Request created on that site — by *another*
		suite — is then handed the very name we just freed, and inherits the dangling link from our
		cancelled (undeletable) Payment Entry. That is what broke the M-Pesa tests: they could no
		longer delete their own Payment Request, because one of ours was still pointing at its name.

		Cancelling alone is sufficient. ERPNext's `set_as_paid` deduplicates on
		`Payment Entry.reference_no` filtered to `docstatus = 1`, and the mocks are static — every
		Stripe session comes back as `cs_ok` — so a left-behind *submitted* entry would be reused as
		if it were this run's. A *cancelled* one matches nothing.

		Committed on its own: the code under test commits (webhook durability, `set_as_paid`), so a
		rollback on one failure would otherwise undo every retirement before it.
		"""
		try:
			doc = frappe.get_doc(doctype, name)
			if doc.docstatus == 1:
				doc.flags.ignore_permissions = True
				doc.cancel()
				frappe.db.commit()  # nosemgrep - isolate this document's teardown from the next one's
		except Exception:
			# A dependant may already have cancelled it; only this document's work is discarded.
			frappe.db.rollback()

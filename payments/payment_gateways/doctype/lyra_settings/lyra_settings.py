# Copyright (c) 2026, Dokos SAS and contributors
# For license information, please see license.txt

"""Lyra (REST API V4 / "krypton") gateway settings.

Lyra is the PSP behind the krypton platform shared with PayZen and Systempay, so the same integration
serves all three by changing ``api_base_url``. This module holds the settings doctype controller plus
the pure, framework-light helpers the v2 controller relies on:

- ``verify_kr_hash`` — HMAC-SHA256 verification of a signed ``kr-answer`` (IPN / browser return).
- ``parse_ipn_body`` — decode a notification body into one canonical shape, whether it arrived as
  JSON (REST notification) or ``application/x-www-form-urlencoded`` (form notification).
"""

import hmac
import json
from hashlib import sha256
from urllib.parse import parse_qs, quote

import frappe
from frappe import _
from frappe.utils import (
	call_hook_method,
	flt,
	get_url,
	now_datetime,
	pretty_date,
	time_diff_in_hours,
)

from payments.payouts import settlement_accounts_ready
from payments.utils import create_payment_gateway
from payments.utils.utils import PaymentGatewayController

# The SFTP server every Lyra Collect merchant is activated on. Only a hint: the field stays editable
# because PayZen and Systempay merchants are activated elsewhere.
_SETTLEMENT_SFTP_HOST = "vadftp-secure.sftp.lyra-network.com"

# Lyra serves a journal from /log uncompressed for 7 days, then gzipped for another 14 before purging
# it. Only the uncompressed copy is within reach of the pull, so this — not the 21-day total — is the
# window in which a settlement file can still be booked automatically.
_PLAIN_FILE_DAYS = 7

# Everything the settlement connection needs beyond host / username / password. None of it is a form
# field: each value is a property of Lyra's feed rather than a preference, and getting one of them
# wrong breaks the pull silently weeks later.
_SETTLEMENT_CONNECTION_DEFAULTS = {
	"port": 22,
	"auth_method": "Password",
	# Lyra drops the JRFI journals in /log and the account is read-only, so nothing can be moved or
	# deleted afterwards: no archive path, no error path, no auto-delete.
	"remote_path": "/log",
	"archive_path": None,
	"error_path": None,
	"auto_delete_files": 0,
	# The files are consumed by the Lyra sweep, not imported by DDH: DDH only fetches and captures them.
	"transport_only": 1,
	# Enabled from the start: `settlement_accounts_ready` holds the sweep back until the accounts
	# exist, so polling early only builds a backlog the first complete sweep books in one go.
	"enabled": 1,
}

# The capture-only mapping that makes DDH poll the connection. It has no target DocType, so files stop
# at Captured, which is what the sweep reads.
_SETTLEMENT_MAPPING_DEFAULTS = {
	"source_doctype": "DDH Connection",
	"source_path": "/log",
	# Files land from ~21:00 Lyra time; the daily `ingest_payouts` books them a few hours later.
	"schedule_type": "Cron",
	"cron_expression": "0 22 * * *",
	# Never a bare ".*": once a journal is gzipped it no longer matches, which is what keeps a .gz out
	# of the feed.
	"file_name_pattern": r"_JRFI_.*\.csv$",
	"enabled": 1,
}
# DDH keeps the retained copy of a captured file in a storage; a local one is enough for a file the
# sweep reads once.
_SETTLEMENT_STORAGE_TITLE = "Lyra settlement files"

# One poll a night, plus room for a late scheduler run.
_STALE_POLL_HOURS = 26
# Poll at 22:00, book on the next daily run: a pending file is normally hours old, never days.
_STALE_PENDING_HOURS = 48

def verify_kr_hash(kr_answer_raw: str, kr_hash: str, key: str) -> bool:
	"""Return True when ``kr_hash`` is the HMAC-SHA256 of ``kr_answer_raw`` under ``key``.

	Lyra signs the ``kr-answer`` string, but transmits it with forward slashes escaped (``\\/``); the
	hash is computed over the *unescaped* form. Replacing ``\\/`` → ``/`` is idempotent, so it is safe
	to apply even to a JSON-notification body where the parser already unescaped them.
	"""
	if not (kr_answer_raw and kr_hash and key):
		return False
	normalized = kr_answer_raw.replace("\\/", "/")
	computed = hmac.new(key.encode(), normalized.encode(), sha256).hexdigest()
	return hmac.compare_digest(computed, kr_hash)


def parse_ipn_body(raw: str) -> dict:
	"""Decode a Lyra notification body into one canonical dict, regardless of transport format.

	Lyra delivers the notification either as JSON (``{"kr-answer": "<json string>", "kr-hash": ...}``,
	the REST API notification) or form-encoded (``kr-answer=<json>&kr-hash=...``, the legacy form
	notification). Both carry a ``kr-answer`` *string* that is itself JSON — kept intact for signature
	verification and parsed for convenience.

	Returns ``{"kr-hash", "kr-hash-key", "kr-hash-algorithm", "kr-answer-type", "kr-answer-raw",
	"kr-answer"}`` where ``kr-answer-raw`` is the signed string and ``kr-answer`` is its parsed object.
	"""
	raw = (raw or "").strip()
	if not raw:
		return {}

	if raw[:1] in "{[":
		outer = json.loads(raw)
	else:
		outer = {k: v[0] for k, v in parse_qs(raw).items()}

	answer_raw = outer.get("kr-answer")
	answer: dict = {}
	if isinstance(answer_raw, str) and answer_raw:
		try:
			answer = json.loads(answer_raw)
		except (ValueError, TypeError):
			answer = {}
	elif isinstance(answer_raw, dict):
		# A JSON notification that promoted kr-answer to a nested object (signature can't apply, but the
		# payload is still usable to identify and re-poll the session).
		answer = answer_raw
		answer_raw = json.dumps(answer_raw, separators=(",", ":"))

	return {
		"kr-hash": outer.get("kr-hash"),
		"kr-hash-key": outer.get("kr-hash-key"),
		"kr-hash-algorithm": outer.get("kr-hash-algorithm"),
		"kr-answer-type": outer.get("kr-answer-type"),
		"kr-answer-raw": answer_raw,
		"kr-answer": answer,
	}


def _hours_since(timestamp) -> float:
	return time_diff_in_hours(now_datetime(), timestamp)


def _signal(label: str, ok, good: str, bad: str, link: dict | None = None) -> dict:
	"""One row of the settlement pull panel: what it checks, whether it holds, and what to do.

	``link`` is a ``{"href", "label"}`` shortcut to the rows the detail is counting. Callers pass it
	only once that list has something in it — a shortcut to an empty list reads as a second failure —
	which is also why it survives on a green row: files can be waiting healthily and still be worth
	opening.
	"""
	return {"label": label, "ok": bool(ok), "detail": good if ok else bad, "link": link}


class LyraSettings(PaymentGatewayController):
	def validate(self):
		self.api_base_url = (self.api_base_url or "").rstrip("/")
		field = self._password_field()
		if not (self.get(field) or self.get_password(field, raise_exception=False)):
			frappe.throw(_("The password is required when the gateway is in {0} mode.").format(self.mode))

	def on_update(self):
		gateway = "Lyra-" + self.gateway_name
		create_payment_gateway(gateway, settings="Lyra Settings", controller=self.gateway_name)
		call_hook_method("payment_gateway_enabled", gateway=gateway)

		webhook_url = get_url("/api/method/payments.webhooks.handle") + "?gateway=" + quote(gateway)
		if self.webhook_url != webhook_url:
			self.db_set("webhook_url", webhook_url)

	def _password_field(self) -> str:
		return "production_password" if self.mode == "Production" else "test_password"

	def get_api_password(self) -> str | None:
		return self.get_password(self._password_field(), raise_exception=False)

	def get_shop_id(self) -> str:
		return self.shop_id

	def validate_transaction_currency(self, currency: str):
		if not currency or len(currency) != 3 or not currency.isalpha():
			frappe.throw(_("Lyra requires a 3-letter ISO 4217 currency code, got '{0}'.").format(currency))

	def get_charges_api(self):
		from payments.payment_gateways.doctype.lyra_settings.api import LyraChargesAPI

		return LyraChargesAPI(self)

	def get_orders_api(self):
		from payments.payment_gateways.doctype.lyra_settings.api import LyraOrdersAPI

		return LyraOrdersAPI(self)

	def get_transactions_api(self):
		from payments.payment_gateways.doctype.lyra_settings.api import LyraTransactionsAPI

		return LyraTransactionsAPI(self)

	@frappe.whitelist()
	def import_jrfi(self, content: str) -> dict:
		"""Parse an uploaded Lyra JRFI settlement file into a draft Payout for review.

		Staged as a draft, never auto-booked: booking a payout's Journal Entry needs the Mode of Payment
		Account accounts configured and is an explicit submit. A wire-total mismatch is flagged as
		``Discrepancy`` with the parser warnings recorded on the payout.
		"""
		from payments.payment_gateways.doctype.lyra_settings.lyra_controller import ingest_jrfi

		return ingest_jrfi("Lyra-" + self._stored_gateway_name(), content, submit=False)

	# ---- card on file ----------------------------------------------------
	def get_registered_card_token(self, customer: str, payment_gateway: str) -> str | None:
		"""The card alias registered for ``customer`` on ``payment_gateway``, if there is one."""
		if not customer:
			return None

		references = frappe.get_cached_doc("Customer", customer).get(
			"payment_gateways_references", {"payment_gateway": payment_gateway}, limit=1
		)
		return references[0].payment_method_id if references else None

	def register_card_token(self, customer: str, payment_gateway: str, token: str) -> None:
		"""Upsert a customer's card alias for this gateway (idempotent — a webhook and a poll redeliver
		the same token).

		Writes the child row directly, as Stripe does, rather than through ``Customer.save()``, which
		would put validation between us and booking a payment that is settling right now.
		"""
		values = {"customer_id": customer, "payment_method": "card", "payment_method_id": token}
		existing = frappe.db.get_value(
			"Payment Gateways References",
			{"parenttype": "Customer", "parent": customer, "payment_gateway": payment_gateway},
			["name", "payment_method_id"],
			as_dict=True,
		)

		if existing:
			if existing.payment_method_id == token:
				return
			frappe.db.set_value("Payment Gateways References", existing.name, values)
		else:
			reference = frappe.new_doc("Payment Gateways References")
			reference.update(
				{
					"parenttype": "Customer",
					"parentfield": "payment_gateways_references",
					"parent": customer,
					"payment_gateway": payment_gateway,
					**values,
				}
			)
			reference.insert(ignore_permissions=True)

		# Clear the cached Customer doc, now stale since the row was written straight to the database.
		frappe.clear_document_cache("Customer", customer)

	def immediate_payment_processing(
		self, reference, customer, amount, currency, description, metadata, transaction_date=None
	):
		"""Charge a customer's registered card off-session — ERPNext's entry point for a Subscription
		renewal, called once ``can_make_immediate_payment`` has seen a registered card."""
		from payments.controllers import PaymentController

		payment_request = frappe.get_doc("Payment Request", reference)
		token = self.get_registered_card_token(customer, payment_request.payment_gateway)
		if not token:
			frappe.throw(
				_(
					"{0} has no card registered with {1}, so this payment cannot be charged automatically."
				).format(customer, payment_request.payment_gateway)
			)

		# Charge the caller's amount, not a re-derived one.
		tx_data = payment_request.get_tx_data()
		tx_data.update({"amount": flt(amount), "currency": currency})

		controller = PaymentController.for_gateway(payment_request.payment_gateway)
		gateway_reference = controller.charge_saved_token(tx_data, token)
		if payment_request.meta.has_field("payment_session_log"):
			payment_request.db_set("payment_session_log", controller.psl.name)
		return gateway_reference

	# ---- settlement pull (Dokos Data Hub) --------------------------------
	@frappe.whitelist(methods=["POST"])
	def configure_settlement_pull(self, host: str, username: str, password: str | None = None) -> dict:
		"""Create — or re-credential — the DDH Connection that pulls this gateway's JRFI files.

		POST only: the password is an argument, and a GET would leave it in every access log between
		the browser and the site. The SFTP login is proven before anything is written, so a typo leaves
		no half-configured connection behind. An empty ``password`` on an existing connection keeps the
		stored one.

		Returns the same payload as :func:`get_settlement_pull_status` so the panel re-renders from one
		response.
		"""
		# `run_doc_method` only proves read on the way in, and `db_set` below checks nothing itself.
		self.check_permission("write")
		self._assert_ddh_installed()
		linked = self._linked_connection()
		frappe.has_permission("DDH Connection", "write" if linked else "create", throw=True)

		if linked:
			connection = frappe.get_doc("DDH Connection", linked)
			self._assert_no_import_mapping(connection)
			self._assert_password_is_used(connection, password)
		else:
			connection = self._new_connection()
			if not password:
				frappe.throw(_("A password is required to open the SFTP session to {0}.").format(host))

		# Only the credentials on an existing connection: the rest of it may have been set up by hand,
		# which is the documented way out of a title collision.
		connection.host = host
		connection.username = username
		if password:
			connection.password = password

		connection.transport_only = 1
		self._assert_sftp_reachable(connection)
		self._ensure_capture_storage(connection)
		connection.save(ignore_permissions=False)
		self._ensure_capture_mapping(connection)

		if not linked:
			# `update_modified=False` keeps the open form's copy valid, so the panel can re-render
			# without a reload that would throw away whatever else the operator was editing.
			self.db_set("ddh_connection", connection.name, update_modified=False)
		return self._settlement_pull_status()

	def _settlement_pull_status(self) -> dict:
		"""Everything the Settlement pull panel renders, in one read-only call."""
		ddh_installed = bool(frappe.db.exists("DocType", "DDH Connection"))
		# `ddh_connection` is a plain Link that anyone who can write Lyra Settings may repoint, so the
		# connection's host and username are only ever read back to someone who could have read them
		# on DDH itself. Without that permission the panel shows what it would for no connection at
		# all — which is also all this user could do anything about.
		can_read_connection = ddh_installed and bool(frappe.has_permission("DDH Connection", "read"))
		linked = self._linked_connection() if can_read_connection else None
		connection = (
			frappe.db.get_value(
				"DDH Connection",
				linked,
				["name", "host", "username", "enabled", "last_polled_at"],
				as_dict=True,
			)
			if linked
			else None
		)

		return {
			"ddh_installed": ddh_installed,
			"can_configure": ddh_installed
			and bool(frappe.has_permission("DDH Connection", "write" if linked else "create")),
			"connection": connection.name if connection else None,
			"host": connection.host if connection else _SETTLEMENT_SFTP_HOST,
			"username": connection.username if connection else None,
			"signals": self._settlement_signals(connection) if connection else [],
		}

	def _linked_connection(self) -> str | None:
		"""The connection this gateway pulls from, or None when unset or left dangling by a deletion.

		Read from the database rather than from ``self``: this runs as a whitelisted doc method, so
		``self`` carries whatever the caller posted, not necessarily what is stored.
		"""
		linked = frappe.db.get_value(self.doctype, self.name, "ddh_connection")
		return linked if linked and frappe.db.exists("DDH Connection", linked) else None

	def _stored_gateway_name(self) -> str:
		"""The saved gateway name, for the same reason :meth:`_linked_connection` reads from the DB.

		An unsaved edit to the field would otherwise name the connection after a gateway that does not
		exist, and point the panel's counts at it.
		"""
		return frappe.db.get_value(self.doctype, self.name, "gateway_name")

	def _new_connection(self):
		# Per gateway, since Lyra Settings is not a Single: one Collect contract, one SFTP feed.
		title = f"Lyra settlement — {self._stored_gateway_name()}"
		if frappe.db.exists("DDH Connection", title):
			frappe.throw(
				_(
					"A DDH Connection named {0} already exists. If it is the one that pulls this gateway's "
					"settlement files, select it in the DDH Connection field and save, then press this "
					"button again; otherwise rename it."
				).format(title)
			)

		connection = frappe.new_doc("DDH Connection")
		connection.title = title
		connection.update(_SETTLEMENT_CONNECTION_DEFAULTS)
		return connection

	def _assert_ddh_installed(self) -> None:
		if not frappe.db.exists("DocType", "DDH Connection"):
			frappe.throw(_("The settlement pull requires the Dokos Data Hub app on this site."))

	def _assert_no_import_mapping(self, connection) -> None:
		"""Refuse a connection whose files an import mapping already consumes.

		A mapping with a target DocType takes the file to ``Completed`` and settlement stops with no
		error anywhere — and since an empty file name pattern matches everything, a catch-all is the
		default shape of a lazily-configured mapping, not a hypothetical. DDH refuses such a mapping on a
		Transport Only connection, but a connection created by hand may carry one from before.
		"""
		mapping = _import_mapping(connection.name)
		if mapping:
			frappe.throw(
				_(
					"DDH Connection {0} has an enabled import mapping ({1}), which would consume the "
					"settlement files before they can be booked. The settlement pull needs a connection of "
					"its own, whose mappings have no target DocType."
				).format(connection.name, mapping)
			)

	def _ensure_capture_storage(self, connection) -> None:
		"""Give the connection a local storage to retain captured files in, unless it has one."""
		if connection.get("s3_storage"):
			return
		if not frappe.db.exists("DDH S3 Storage", _SETTLEMENT_STORAGE_TITLE):
			frappe.has_permission("DDH S3 Storage", "create", throw=True)
			frappe.get_doc(
				{
					"doctype": "DDH S3 Storage",
					"title": _SETTLEMENT_STORAGE_TITLE,
					"storage_provider": "Local Filesystem",
				}
			).insert()
		connection.s3_storage = _SETTLEMENT_STORAGE_TITLE

	def _ensure_capture_mapping(self, connection) -> None:
		"""Create the capture-only mapping that makes DDH poll the connection, once."""
		if frappe.db.exists("DDH Mapping", {"source_doctype": "DDH Connection", "source_name": connection.name}):
			return
		frappe.has_permission("DDH Mapping", "create", throw=True)
		frappe.get_doc(
			{
				"doctype": "DDH Mapping",
				"title": f"{connection.title} — capture",
				"source_name": connection.name,
				**_SETTLEMENT_MAPPING_DEFAULTS,
			}
		).insert()

	def _assert_password_is_used(self, connection, password: str | None) -> None:
		"""Refuse a password the connection would store and never use.

		``_open_sftp_client`` branches on ``auth_method``: on a key-based connection the SFTP test
		passes on the key, so a rotation typed here would report success while the credential it was
		meant to replace stays live.
		"""
		if password and connection.auth_method == "SSH Key":
			frappe.throw(
				_(
					"DDH Connection {0} authenticates with an SSH key, so a password entered here would be "
					"stored without ever being used. Rotate the key on the connection itself, or switch it "
					"to password authentication first."
				).format(connection.name)
			)

	def _assert_sftp_reachable(self, connection) -> None:
		"""Prove the credentials before writing anything, so a failed attempt leaves nothing behind.

		The underlying error is passed through verbatim — DDH surfaces paramiko's own exceptions and
		translating those belongs upstream. Naming the host and user is what makes it actionable here.
		"""
		try:
			connection.test_connection()
		except Exception as exc:
			frappe.throw(
				_("Could not open an SFTP session to {0} as {1}: {2}").format(
					connection.host, connection.username, exc
				),
				title=_("SFTP connection failed"),
			)

	def _settlement_signals(self, connection) -> list[dict]:
		"""The health of the pull, one row per thing that silently stops it."""
		gateway = "Lyra-" + self._stored_gateway_name()
		mapping = _import_mapping(connection.name)
		pending_filters = settlement_file_filters(connection.name, "Captured")
		pending = frappe.db.count("DDH Inbound File", pending_filters)
		oldest_pending = frappe.db.get_value(
			"DDH Inbound File", pending_filters, "fetched_at", order_by="fetched_at asc"
		)
		failed = frappe.db.count("DDH Inbound File", settlement_file_filters(connection.name, "Failed"))
		# Scoped to the settlement issues `_raise_settlement_issue` opens, so a chargeback on a payment
		# session does not read as a settlement failure.
		issues = frappe.db.count(
			"Payment Reconciliation Issue",
			{"payment_gateway": gateway, "reference_doctype": "DDH Inbound File", "status": "Open"},
		)
		accounts_ready = settlement_accounts_ready(gateway)

		return [
			_signal(
				_("Connection enabled"),
				connection.enabled,
				# No poll time here: the connection owns its schedule and a hand-made one, which the
				# README documents, keeps DDH's own default instead of this doctype's cron.
				_("Polling {0}.").format(connection.host),
				_("The connection is disabled — nothing is being pulled."),
			),
			_signal(
				_("Last poll"),
				connection.last_polled_at and _hours_since(connection.last_polled_at) <= _STALE_POLL_HOURS,
				_("Last polled {0}.").format(pretty_date(connection.last_polled_at)),
				_("Last polled {0} — the nightly poll is not running.").format(
					pretty_date(connection.last_polled_at)
				)
				if connection.last_polled_at
				else _("Never polled."),
			),
			_signal(
				_("No import mapping"),
				not mapping,
				_("No import mapping consumes these files, so the sweep can book them."),
				_("Mapping {0} is enabled on this connection and swallows the settlement files.").format(
					mapping
				),
			),
			_signal(
				_("Files waiting"),
				not oldest_pending or _hours_since(oldest_pending) <= _STALE_PENDING_HOURS,
				_("{0} file(s) waiting to be booked.").format(pending) if pending else _("Nothing waiting."),
				_("{0} file(s) waiting, the oldest fetched {1}.").format(
					pending, pretty_date(oldest_pending)
				),
				link={
					"href": f"/app/ddh-inbound-file?status=Captured&source_name={quote(connection.name)}",
					"label": _("View the waiting files"),
				}
				if pending
				else None,
			),
			_signal(
				_("Accounts ready"),
				accounts_ready,
				_("The payout Journal Entry has its accounts."),
				_(
					"The Lyra Mode of Payment Account is incomplete, so the pull is paused and files "
					"accumulate. Set the clearing, fee and tax accounts and the bank default account."
				),
			),
			_signal(
				_("Failed files"),
				not failed and not issues,
				_("No file failed to book."),
				_(
					"{0} failed file(s) and {1} open reconciliation issue(s). Repair and retry them within "
					"{2} days of the file's arrival, after which Lyra serves it compressed and the pull can "
					"no longer read it — it has to be imported by hand."
				).format(failed, issues, _PLAIN_FILE_DAYS),
				link={
					"href": "/app/payment-reconciliation-issue?"
					+ f"status=Open&reference_doctype={quote('DDH Inbound File')}"
					+ f"&payment_gateway={quote(gateway)}",
					"label": _("Open reconciliation issues"),
				}
				if issues
				else None,
			),
		]


def _import_mapping(connection: str) -> str | None:
	"""An enabled mapping on the connection that imports files into a DocType, if any."""
	return frappe.db.get_value(
		"DDH Mapping",
		{
			"source_doctype": "DDH Connection",
			"source_name": connection,
			"enabled": 1,
			"target_doctype": ("is", "set"),
		},
	)


def settlement_file_filters(connection: str, status: str) -> dict:
	"""Filters for the inbound files of a transport-only settlement connection.

	DDH captures those files without importing them, so they carry no target DocType. The source is
	matched, not a link field: DDH Inbound File points at its connection through ``source_name``.
	"""
	return {
		"source_doctype": "DDH Connection",
		"source_name": connection,
		"status": status,
		"target_doctype": ("is", "not set"),
	}


@frappe.whitelist()
def get_settlement_pull_status(gateway_settings: str) -> dict:
	"""The Settlement pull panel's payload for one Lyra Settings row.

	A plain function rather than a doc method: the panel re-renders on every form refresh and reads
	nothing from the client's copy of the doc, so going through ``run_doc_method`` would only post the
	whole document back and let ``check_if_latest`` fail a read the operator never asked for.
	"""
	settings = frappe.get_doc("Lyra Settings", gateway_settings)
	settings.check_permission("read")
	return settings._settlement_pull_status()

# Copyright (c) 2026, Dokos and contributors
# See license.txt

"""The settlement sweep against DDH's transport-only model, without Dokos Data Hub installed.

DDH leaves a transport-only connection's files at ``Captured`` with no target DocType; the sweep reads
them through ``source_doctype`` / ``source_name``. These tests mock the database so they run on CI,
which installs only payments + erpnext.
"""

import unittest
from unittest.mock import MagicMock, patch

import frappe

from payments.payment_gateways.doctype.lyra_settings import lyra_controller, lyra_settings
from payments.payment_gateways.doctype.lyra_settings.lyra_controller import LyraController
from payments.payment_gateways.doctype.lyra_settings.lyra_settings import (
	LyraSettings,
	settlement_file_filters,
)


def _settings_doc():
	return object.__new__(LyraSettings)


class TestSettlementFileFilters(unittest.TestCase):
	def test_reads_the_connection_through_the_source_not_a_link_field(self):
		self.assertEqual(
			settlement_file_filters("CONN", "Captured"),
			{
				"source_doctype": "DDH Connection",
				"source_name": "CONN",
				"status": "Captured",
				"target_doctype": ("is", "not set"),
			},
		)


class TestSyncPayoutsReadsCapturedFiles(unittest.TestCase):
	def _controller(self):
		settings = MagicMock()
		settings.get.side_effect = lambda key, default=None: {"ddh_connection": "CONN"}.get(key, default)
		return LyraController("Lyra-Test", settings=settings)

	def test_sweeps_the_captured_files_of_the_connection_and_closes_each(self):
		controller = self._controller()
		with (
			patch.object(frappe.db, "exists", return_value=True),
			patch.object(lyra_controller, "settlement_accounts_ready", return_value=True),
			patch.object(frappe, "get_all", return_value=["F1", "F2"]) as get_all,
			patch.object(LyraController, "_ingest_settlement_file") as ingest,
		):
			controller.sync_payouts()

		self.assertEqual(get_all.call_args.args[0], "DDH Inbound File")
		self.assertEqual(get_all.call_args.kwargs["filters"], settlement_file_filters("CONN", "Captured"))
		self.assertEqual([c.args[0] for c in ingest.call_args_list], ["F1", "F2"])

	def test_a_booked_file_is_completed_so_the_next_sweep_skips_it(self):
		controller = self._controller()
		controller.gateway = "Lyra-Test"
		inbound = MagicMock()
		inbound.get_file_stream.return_value.__enter__.return_value.read.return_value = b"raw"
		with (
			patch.object(frappe, "get_doc", return_value=inbound),
			patch.object(frappe.db, "savepoint"),
			patch.object(frappe.db, "commit"),
			patch.object(frappe.db, "set_value"),
			patch.object(lyra_controller, "_assert_payout_booked"),
			patch.object(lyra_controller, "ingest_jrfi", return_value={"payout": "P1"}, create=True),
		):
			controller._ingest_settlement_file("F1")

		inbound.set_status.assert_called_once_with("Completed", error_message="")

	def test_no_connection_means_no_query(self):
		controller = self._controller()
		controller.settings.get.side_effect = lambda key, default=None: default
		with patch.object(frappe, "get_all") as get_all:
			controller.sync_payouts()
		get_all.assert_not_called()


class TestSettlementConfiguration(unittest.TestCase):
	def test_import_mapping_lookup_ignores_capture_only_mappings(self):
		with patch.object(frappe.db, "get_value", return_value=None) as get_value:
			self.assertIsNone(lyra_settings._import_mapping("CONN"))
		filters = get_value.call_args.args[1]
		self.assertEqual(filters["target_doctype"], ("is", "set"))
		self.assertEqual(filters["source_name"], "CONN")

	def test_an_import_mapping_blocks_the_connection(self):
		with patch.object(lyra_settings, "_import_mapping", return_value="MAP-1"):
			with self.assertRaises(frappe.ValidationError) as ctx:
				_settings_doc()._assert_no_import_mapping(MagicMock(name="conn"))
		self.assertIn("MAP-1", str(ctx.exception))

	def test_capture_mapping_has_no_target_and_is_created_once(self):
		connection = MagicMock()
		connection.name = connection.title = "Lyra settlement - X"
		with (
			patch.object(frappe.db, "exists", return_value=False),
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(frappe, "get_doc") as get_doc,
		):
			_settings_doc()._ensure_capture_mapping(connection)
		values = get_doc.call_args.args[0]
		self.assertEqual(values["doctype"], "DDH Mapping")
		self.assertEqual(values["source_name"], connection.name)
		self.assertNotIn("target_doctype", values)
		self.assertEqual(values["source_path"], "/log")
		get_doc.return_value.insert.assert_called_once()

		with (
			patch.object(frappe.db, "exists", return_value=True),
			patch.object(frappe, "get_doc") as get_doc,
		):
			_settings_doc()._ensure_capture_mapping(connection)
		get_doc.assert_not_called()

	def test_capture_storage_is_local_and_only_created_when_missing(self):
		connection = MagicMock()
		connection.get.return_value = None
		with (
			patch.object(frappe.db, "exists", return_value=False),
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(frappe, "get_doc") as get_doc,
		):
			_settings_doc()._ensure_capture_storage(connection)
		self.assertEqual(get_doc.call_args.args[0]["storage_provider"], "Local Filesystem")
		self.assertEqual(connection.s3_storage, lyra_settings._SETTLEMENT_STORAGE_TITLE)

		connection = MagicMock()
		connection.get.return_value = "EXISTING"
		with patch.object(frappe, "get_doc") as get_doc:
			_settings_doc()._ensure_capture_storage(connection)
		get_doc.assert_not_called()

	def test_connection_defaults_flag_transport_only(self):
		self.assertEqual(lyra_settings._SETTLEMENT_CONNECTION_DEFAULTS["transport_only"], 1)
		self.assertNotIn("file_pattern", lyra_settings._SETTLEMENT_CONNECTION_DEFAULTS)

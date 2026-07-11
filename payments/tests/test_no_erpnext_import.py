# Copyright (c) 2025, Dokos SAS and contributors
# For license information, please see license.txt

import ast
import pathlib

from frappe.tests.utils import FrappeTestCase

import payments


class TestNoErpnextImport(FrappeTestCase):
	def test_no_top_level_erpnext_import(self):
		"""Hard invariant: payments depends only on Frappe/Dodock; ERPNext is optional and auto-wired.

		No payments module may import erpnext at *module top level* (function-local and TYPE_CHECKING
		imports are fine — they don't run at import time). Test modules are exempt: they only ever run
		on a site that has erpnext installed.
		"""
		root = pathlib.Path(payments.__file__).parent
		offenders = []

		for path in root.rglob("*.py"):
			rel = path.relative_to(root)
			if path.name.startswith("test_") or "tests" in rel.parts:
				continue
			tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
			for node in tree.body:  # module top level only
				if isinstance(node, ast.Import):
					if any(a.name == "erpnext" or a.name.startswith("erpnext.") for a in node.names):
						offenders.append(f"{rel}: import {node.names[0].name}")
				elif isinstance(node, ast.ImportFrom):
					module = node.module or ""
					if module == "erpnext" or module.startswith("erpnext."):
						offenders.append(f"{rel}: from {module} import …")

		self.assertEqual(
			offenders, [], "payments modules must not top-level-import erpnext:\n" + "\n".join(offenders)
		)

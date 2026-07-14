# Copyright (c) 2026, Dokos SAS and contributors
# For license information, please see license.txt

"""The payment result pages take their "Continue" target from a query parameter.

They are guest-reachable, which made that parameter a live XSS + open-redirect vector: an attacker
hands a payer a crafted link, and on click (or, on payment-success, on a 4-second timer with no click
at all) the browser follows an attacker-chosen URL — or executes `javascript:` in this site's origin.

Jinja's autoescaping does not help. It stops an attacker breaking *out* of the attribute; it does
nothing about `javascript:alert(1)`, which needs no escaping to be dangerous.
"""

from frappe.tests.utils import FrappeTestCase

from payments.utils.utils import safe_redirect_url


class TestSafeRedirectUrl(FrappeTestCase):
	def test_javascript_uri_is_refused(self):
		"""The XSS case: this would run in the site's origin when the payer clicks Continue."""
		for payload in (
			"javascript:alert(1)",
			"JavaScript:alert(1)",
			"  javascript:alert(document.cookie)",
			"java\tscript:alert(1)",
			"\njavascript:alert(1)",
			"data:text/html;base64,PHNjcmlwdD5hbGVydCgxKTwvc2NyaXB0Pg==",
			"vbscript:msgbox(1)",
		):
			self.assertEqual(safe_redirect_url(payload), "/", f"allowed {payload!r}")

	def test_offsite_urls_are_refused(self):
		"""The open-redirect case: a phishing hop away from a payment confirmation page."""
		for payload in (
			"https://evil.tld/login",
			"http://evil.tld",
			"//evil.tld",  # protocol-relative
			"/\\evil.tld",  # some browsers also treat this as protocol-relative
			"/%2f/evil.tld",
		):
			self.assertEqual(safe_redirect_url(payload), "/", f"allowed {payload!r}")

	def test_empty_target_falls_back_to_root(self):
		self.assertEqual(safe_redirect_url(None), "/")
		self.assertEqual(safe_redirect_url(""), "/")
		self.assertEqual(safe_redirect_url("   "), "/")

	def test_same_site_paths_still_work(self):
		"""The fix must not break the legitimate flow it exists to serve."""
		self.assertEqual(safe_redirect_url("/me"), "/me")
		self.assertEqual(safe_redirect_url("/orders/SO-0001"), "/orders/SO-0001")
		self.assertEqual(safe_redirect_url("/cart?step=2"), "/cart?step=2")

# Copyright (c) 2026, Dokos SAS and contributors
# For license information, please see license.txt

"""Test-only redirection of the v2 gateway clients to a Microcks mock server.

Every v2 gateway ultimately builds its request URLs as ``base + path``. For the end-to-end tests
(:mod:`payments.tests.integration`) we run a Microcks instance seeded with the mock OpenAPI specs
under ``payments/tests/mocks`` and point each gateway at it by returning a Microcks base URL here.

Microcks serves a REST mock at ``{microcks_url}/rest/{Title}/{Version}`` and dispatches on the
operation path from the spec — so the base URL below plus the path each client appends
(``/v1/checkout/sessions``, ``/v2/checkout/orders``, ``/payments`` …) must resolve to a mocked
operation. The ``Title`` (spaces → ``+``) and ``Version`` values here therefore have to match
``info.title`` / ``info.version`` in the corresponding mock spec.

This module is inert unless ``microcks_url`` is set in ``site_config`` (only the test site / CI set
it), so production always talks to the real gateway URLs.
"""

from urllib.parse import urlparse

import frappe

# gateway kind → "{Title}/{Version}" segment of the Microcks mock URL.
# Keep these in lockstep with info.title/info.version in payments/tests/mocks/*-mock.yaml.
_MICROCKS_SERVICES = {
	"Stripe": "Stripe+API/1.0.0",
	"Stancer": "Stancer+API/2.0.0",
	"GoCardless": "GoCardless+API/1.0.0",
	"Braintree": "Braintree+API/1.0.0",
	"PayPal": "PayPal+API/2.0.0",
	"HelloAsso": "HelloAsso+API/5.0.0",
	"Lyra": "Lyra+API/4.0.0",
}

# The real bases each gateway falls back to when Microcks is not configured. They live here so the
# call sites read as "mock or real" in one expression, and so the seam owns the whole decision.
STRIPE_API_BASE = "https://api.stripe.com"
STANCER_API_BASE = "https://api.stancer.com/v2/"
LYRA_API_BASE = "https://api.lyra.com"


def microcks_base_url(kind: str) -> str | None:
	"""Base URL of the Microcks mock for a gateway ``kind``, or ``None``.

	Returns a URL only when ``microcks_url`` is configured in ``site_config``; otherwise ``None`` so
	callers fall back to the gateway's real base URL. ``kind`` is one of the keys of
	:data:`_MICROCKS_SERVICES`.
	"""
	root = frappe.conf.get("microcks_url")
	if not root:
		return None
	service = _MICROCKS_SERVICES.get(kind)
	if not service:
		return None
	return f"{root.rstrip('/')}/rest/{service}"


def stancer_base_url() -> str:
	"""Stancer's API base, mock or real. Always ends with ``/`` — callers do ``f"{base}{path}"``."""
	mock = microcks_base_url("Stancer")
	return f"{mock}/" if mock else STANCER_API_BASE


def lyra_base_url(settings) -> str:
	"""Lyra's API base, mock or real. No trailing slash — callers append ``/api-payment/V4/...``.

	The real base is per-shop (``api_base_url`` on the settings, so PayZen/Systempay work too); it falls
	back to Lyra Collect when unset.
	"""
	mock = microcks_base_url("Lyra")
	if mock:
		return mock
	return (getattr(settings, "api_base_url", None) or LYRA_API_BASE).rstrip("/")


def patch_gocardless_client(client) -> None:
	"""Make the GoCardless SDK keep Microcks' ``/rest/{Title}/{Version}`` prefix. No-op in production.

	``gocardless_pro`` accepts a ``base_url``, but then builds every request as
	``urljoin(base_url, "/payments")`` — and ``urljoin`` *discards* the base's path whenever the second
	argument is absolute, which it always is. So the prefix would be silently thrown away and every
	call would 404 against the mock. Concatenating is what the SDK means, and what it does whenever the
	base has no path (which is the only case it was written for).
	"""
	base = microcks_base_url("GoCardless")
	if not base:
		return
	root = base.rstrip("/")
	client._api_client._url_for = lambda path: f"{root}{path}"


def braintree_environment():
	"""A ``braintree.Environment`` pointing at Microcks, or ``None`` to use Sandbox/Production.

	Braintree is the one gateway whose SDK gives no room for a URL path prefix: it builds every
	request as ``Configuration.base_url() + "/merchants/<id>/…"``, and ``base_url()`` is just
	``protocol + server_and_port``. Microcks only serves under ``/rest/{Title}/{Version}``, so the
	prefix has to be smuggled in through ``server_and_port`` — see :class:`_MicrocksBraintreeEnvironment`.
	"""
	url = microcks_base_url("Braintree")
	if not url:
		return None

	import braintree

	class _MicrocksBraintreeEnvironment(braintree.Environment):
		"""A Braintree Environment that keeps Microcks' ``/rest/{Title}/{Version}`` path prefix.

		``Environment.protocol`` picks http vs https by comparing the *raw* port against the string
		``"443"``, so the port is passed as a string and ``is_ssl`` is False — which keeps the SDK on
		plain HTTP to the mock.
		"""

		def __init__(self, mock_url: str):
			parsed = urlparse(mock_url)
			super().__init__(
				"microcks",
				parsed.hostname,
				str(parsed.port or 80),
				"http://auth.invalid",  # never called: the mock needs no OAuth handshake
				False,  # is_ssl
				None,  # ssl_certificate
				"",  # graphql_server
				"",  # graphql_port
			)
			self.path_prefix = parsed.path.rstrip("/")

		@property
		def server_and_port(self):
			return f"{self.server}:{self.port}{self.path_prefix}"

	return _MicrocksBraintreeEnvironment(url)

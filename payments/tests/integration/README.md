# Gateway integration tests (Microcks-backed)

End-to-end tests that drive **real HTTP** from every v2 payment gateway to a
[Microcks](https://microcks.io) mock server, covering the full payment lifecycle:
initiation, the redirect leg, webhook ingress, reconciliation, and payouts.

Unlike the unit tests (which inject `settings=MagicMock()` and assert on
`call_args`), these exercise the whole stack — `PaymentController.initiate` → the
concrete controller → the vendor SDK → `requests` → HTTP → response mapping →
the `Payment Session Log` state machine — so they catch auth-flow, header,
URL-assembly, serialization and status-mapping regressions that a mock at the
method boundary cannot see.

They already have. Two gateways were, in production, comprehensively broken in
ways no unit test could see — because the unit tests construct the controller
directly and mock the settings object:

- **PayPal was never actually on v2.** `create_payment_gateway("PayPal")` was
  called without `settings=`, leaving `Payment Gateway.gateway_settings` NULL —
  and that is the field `is_v2_gateway` looks up in the `payment_v2_controllers`
  hook. It answered False, PayPal stayed on the v1 flow, and
  `paypal_controller.py` was dead code.
- **No GoCardless webhook could ever be verified.** `_verify_webhook_signature`
  read the secret from `webhook_secret` (the field is `webhooks_secret`), called
  `gocardless_pro.Webhook.parse` (there is no such attribute — the parser is the
  module `gocardless_pro.webhooks`), and passed its arguments in the wrong order.
  All three were swallowed by a bare `except`, so it returned False every time
  and every GoCardless event was rejected. It also expected a bare event, while
  GoCardless only ever posts an `{"events": [...]}` envelope.

Both are fixed; the tests are what found them.

## How it works

- Every gateway builds its request URLs from a base. A single seam,
  [`payments/_microcks.py`](../../_microcks.py), redirects that base to the
  Microcks mock **only when `microcks_url` is set in site_config**. It is inert
  in production, where it returns `None` and every call site falls back to the
  real URL.
- Microcks serves each gateway at `{microcks_url}/rest/{Title}/{Version}` and
  dispatches on the operation path from the spec. The mock specs live in
  [`payments/tests/mocks`](../mocks) — one per gateway; their
  `info.title`/`info.version` must match `_MICROCKS_SERVICES` in `_microcks.py`.
- The suite **skips cleanly** when `microcks_url` is unset or Microcks is
  unreachable (`base.MicrocksPaymentTestCase.setUpClass`), so it never blocks a
  run without Docker.

### Run it locally

```bash
# start + seed the mocks (paths resolve relative to the script)
payments/tests/mocks/microcks-up.sh
bench --site <site> set-config microcks_url http://localhost:8585
bench --site <site> run-tests --app payments --module payments.tests.integration.test_checkout_e2e

bench --site <site> set-config microcks_url ""     # prove the skip contract
```

CI does not use the script — it brings Microcks up as a service and seeds the
same specs via `curl`, then sets `microcks_url` (see `.gitlab-ci.yml`).

`microcks-uber` keeps its services in memory, so it forgets them whenever the
container restarts — and the suite then fails in `setUpClass` with a 404 rather
than skipping, because the server *is* answering, just empty. Re-run
`microcks-up.sh` (it is idempotent) and they come back.

## Two things the SDKs do not let you do

Both were found the hard way; both are the reason `_microcks.py` is more than a
string-formatting function.

**Braintree has no hook for a URL path prefix.** It builds every request as
`Configuration.base_url() + "/merchants/<id>/…"`, where `base_url()` is just
`protocol + server_and_port`. Microcks only serves under
`/rest/{Title}/{Version}`, so the prefix has to be smuggled in by subclassing
`braintree.Environment` and overriding `server_and_port`. (It also speaks XML,
not JSON — hence `braintree-mock.yaml` being the odd one out.)

**GoCardless accepts a `base_url` and then throws half of it away.** It builds
each URL as `urljoin(base_url, "/payments")`, and `urljoin` discards the base's
path whenever the second argument is absolute — which it always is. So the
`/rest/…` prefix vanishes and every call 404s. `patch_gocardless_client`
replaces the SDK's `_url_for` with plain concatenation.

## Outbound is mocked; inbound is signed

Microcks mocks the gateways' **outbound** APIs. Webhooks go the other way: the
gateway POSTs to us, and `payments.webhooks.handle` verifies a signature before
believing a single byte. No mock server can supply those — so a test *is* the
gateway: it builds the body, signs it with the same secret the settings doc was
seeded with, and posts it through the real ingress
([`webhook_fixtures.py`](webhook_fixtures.py)).

Two gateways are exceptions, and both matter:

- **PayPal** verifies by *calling PayPal*
  (`POST /v1/notifications/verify-webhook-signature`), so the verdict comes back
  from the mock rather than from a local HMAC. That operation only ever answers
  `SUCCESS`, so the "bad signature → Rejected" case patches
  `PayPalAPI.verify_webhook_signature` for that one assertion, and every other
  PayPal cell runs on real HTTP. (A `JSON_BODY` dispatcher — see "Choosing an
  outcome" — could now drive that verdict from the mock instead and retire the
  patch; nobody has done it yet.)
- **Braintree** has no webhooks at all (`HAS_WEBHOOKS = False`), so the only
  thing to assert is that anything posted for it is rejected.

### `frappe.enqueue` does not run inline in tests

`webhooks.handle` enqueues with the default `is_async=True`. In frappe's
`background_jobs`, `call_directly = now or (not is_async and not frappe.in_test)`
— so the job is **not** run inline even under `frappe.in_test`, and
`enqueue_after_commit=True` defers it onto `db.after_commit` and pushes it to a
real queue. `frappe.flags.in_test` is not a synchronous-enqueue switch.

Without a patch the job would silently never run and every webhook test would
pass vacuously. `MicrocksPaymentTestCase.enqueue_inline()` patches `enqueue` to
call the job directly — which keeps the whole ingress (persist → verify → bucket
→ dedup → enqueue) genuinely end to end, and lets a test assert that a duplicate
event was *not* enqueued a second time.

### Teardown cancels; it cannot delete

Dokos **seals** accounting documents: a submitted Payment Entry or Sales Invoice
can never be deleted (`delete_doc` throws "Sealed documents cannot be deleted").
So teardown cancels what a test created rather than removing it.

Cancelling is not a consolation prize — it is the thing that actually matters.
The mocks are static, so every Stripe session comes back as `cs_ok`; and ERPNext's
`set_as_paid` deduplicates on `Payment Entry.reference_no` **filtered to
`docstatus = 1`**. A submitted entry left behind by an earlier run is therefore
indistinguishable from this run's and gets silently *reused* — no new entry, and
the session links to a stale document. A *cancelled* one matches nothing.
`_purge_mock_payment_entries` cancels any that a crashed run left behind, which is
what makes a run after an unhealthy one clean.

## Choosing an outcome

Microcks dispatches on **path and query parameters, or (for one gateway) the POST body**.
So a test forces success or failure one of three ways:

- **Steer the reference.** After `initiate()`, `db_set` the session's
  `gateway_reference` to the fixture's `failed_ref` (`cs_failed`, `pi_failed`,
  `PM_failed`, `ORD_failed`, `bt_failed`, `ci_failed`). Every `_fetch_remote_state`
  puts that id in the GET path, so the mock answers accordingly — and the SDK,
  the HTTP, the mapping, the transition and `on_failed` all still run for real.
- **Steer the settings doc.** Braintree's `merchant_id` is in the URL path, so a
  second gateway seeded with `mock_fail` gets a declined sale. This is the only
  way to fail a *synchronous* charge, since it is a POST with nothing else to
  dispatch on.
- **Steer the body.** Lyra's every web service is a POST to a fixed path with the
  discriminator — `orderId` — in the JSON body, not the URL. `Order/Get` in
  [`lyra-mock.yaml`](../mocks/lyra-mock.yaml) uses Microcks' `x-microcks-operation`
  extension with a `JSON_BODY` dispatcher to select the response by that field.

Webhook-driven outcomes need no mock at all — the test authors the body.

## Notes for whoever adds the eighth gateway

1. Drop a `<gateway>-mock.yaml` into `payments/tests/mocks/` (the up-script and
   CI both glob, so nothing else to edit) and add it to `_MICROCKS_SERVICES`.
2. Route its base URL through `microcks_base_url(...)` at the *one* place the
   client is built. If it constructs URLs anywhere else, that is a bug the
   suite will find for you.
3. Add an entry to `GATEWAY_FIXTURES` in [`base.py`](base.py) with its scenario
   ids and capability flags. Every shared test body then covers it, and the
   flags mark the cells that genuinely do not apply — rather than omitting them
   silently.
4. If the outcome cannot be selected from the URL (Lyra's case), reach for the
   `JSON_BODY` dispatcher rather than patching around it — see "Choosing an
   outcome" above.

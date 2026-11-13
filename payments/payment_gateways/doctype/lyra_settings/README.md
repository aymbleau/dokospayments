# Lyra payment gateway

Integrates [Lyra](https://docs.lyra.com/fr/rest/V4.0/api) (REST API V4, the "krypton" platform shared
with PayZen and Systempay) as a v2 payment gateway using **hosted payment links** (Payment Orders):
the buyer is redirected to a Lyra-hosted page and back, like Stripe Checkout.

## How settlement works

`_initiate` creates a payment order (`Charge/CreatePaymentOrder`, channel `URL`) whose `orderId` is the
session's correlation id, and returns Lyra's `paymentURL`. The buyer pays there and — thanks to the
`redirectSuccessTimeout` / `redirectErrorTimeout` fields — is redirected automatically to
`/payment-return?psl=…` (without the manual "return to shop" click Lyra shows by default), which
re-polls `Order/Get` for the authoritative result. The scheduled reconciler polls `Order/Get` too.
**Settlement therefore never trusts the browser and does not depend on the IPN** — polling is the
primary path. The IPN is a signed fast-path on top of it.

## Settlement pull (Dokos Data Hub)

`sync_payouts` (called daily by `payments.payouts.ingest_payouts`) sweeps JRFI settlement files that
[Dokos Data Hub](https://gitlab.com/dokos/dokos-data-hub) (DDH) fetched from Lyra's SFTP server. DDH is
transport only here: the connection is flagged **Transport Only** and its single DDH Mapping has no
target DocType, because JRFI is multi-section (TITRE/DETAIL/FIN) and cannot be parsed by DDH's flat
mapping. Each fetched file therefore stops at status `Captured` (DDH keeps a copy in a local
storage), and this sweep is what turns it into a Payout through the same `ingest_jrfi` the manual
import button uses, then closes it as `Completed` so it is never read twice. Sites without DDH installed keep that button as their only path — `ddh_connection`
simply stays empty. The sweep also checks once that the gateway's Mode of Payment Account is configured
at all, and does nothing when it is not: without it every file would fail to book, so leaving them
`Captured` queues them for the first sweep that can settle them.

Per merchant, once the Lyra Collect contract is live:

1. Request SFTP activation from Lyra sales admin (one-time); credentials arrive by return.
2. Install `dokos_data_hub` on the site (`paramiko` must be in the env — DDH imports it lazily but does
   not declare it as a dependency).
3. Lyra Settings → **Settlement pull** → *Configure settlement pull*, and give it the host, username and
   password from the activation. The SFTP login is tested before anything is written, so a wrong
   credential leaves nothing behind; the same button later edits the credentials, with an empty password
   meaning "keep the stored one".
4. Mode of Payment Account for the Lyra mode, on the company the gateway settles for: clearing / fee /
   tax accounts, cost center, and the Bank `default_account`. The pull waits for this rather than
   failing on it — files accumulate as `Captured` and the first sweep that finds the accounts books the
   backlog — so there is no order to respect between steps 3 and 4. The wait is not indefinite though:
   a file is only pullable for 7 days (see below), and once files have been held for two days the sweep
   opens a Payment Reconciliation Issue naming the missing accounts.

The **Settlement pull** panel on the settings form is where the feed is watched afterwards: whether the
connection is enabled, when it last polled, how many files are waiting, whether the accounts are there,
and whether anything failed.

### What the button creates

One DDH Connection per gateway, named `Lyra settlement — <gateway>`, flagged Transport Only and enabled,
with a capture-only DDH Mapping (no target DocType) polling `/log` on cron `0 22 * * *`, and a local
DDH S3 Storage ("Lyra settlement files") where DDH retains the captured files. Everything except host / username / password is fixed, because each value is a property
of Lyra's feed rather than a preference:

- **No import mapping on this connection**, which is why it is dedicated rather than shared with another
  feed. A mapping with a target DocType would take the files to `Completed` and settlement would stop
  with no error anywhere. DDH refuses such a mapping on a Transport Only connection, and the panel flags
  one that exists anyway (a connection created by hand).
- **The mapping's file name pattern is `_JRFI_.*\.csv$`, never empty.** Lyra serves a journal uncompressed for 7 days, then
  gzipped for 14 more before purging it. The pattern is what keeps the `.gz` out of the feed, since a
  `.gz` aborts the whole poll on a connection with no S3 storage. It also means the effective window
  for the pull is **7 days, not 21** — a file older than that can only be imported by hand.
- **No archive path, no error path, no auto-delete**: the Lyra account is read-only.

The connection can also be created by hand and selected in `ddh_connection` — the escape hatch when the
title is already taken, or for an Accounts Manager who cannot create a DDH Connection.

A file is only `Completed` once its Payout carries a reconciliation Journal Entry — a wire that submits
without one (accounts half-configured at step 4, or a draft the manual import left behind) is a `Failed`
file, not a settled one. Every `Failed` file has a Payment Reconciliation Issue behind it, whose details are
refreshed on each new failure and which auto-resolves once a later sweep books the file. A
`Failed` file must be repaired and retried within 7 days of the file's arrival — past that Lyra only
serves it gzipped, the mapping no longer matches it, and it has to be re-imported by hand with the
manual "Import settlement file (JRFI)" button.

A file the sweep could not read at all (SFTP down, credentials rotated) stays `Captured` rather than going
`Failed`: that is a transport problem, and the next nightly sweep retries it without anyone clicking
Retry. Once it is past the 7-day window it goes `Failed` instead, since no retry can succeed and the
sweep takes the oldest files first — left `Captured` it would block every newer file behind it.

Nothing swept at all has two causes. Either DDH stopped producing `Captured` files (the connection or its
mapping was disabled, or an import mapping was added), or the sweep is holding off because the gateway's Mode of Payment Account
is incomplete. Both show up on the **Settlement pull** panel; the second also opens a Payment
Reconciliation Issue once files have been waiting more than two days.

## Per-merchant setup (Back Office Expert)

The "Back Office Expert" is Lyra's advanced merchant admin portal (from the Back Office Marchand:
*Autres actions → Back Office Expert*). Each merchant does this once:

1. **Credentials** — *Paramétrage > Boutique > [shop] > Clés d'API REST*. Copy the **shop id** and the
   **REST password** (both TEST and PRODUCTION) into the Lyra Settings. (The API-keys tab may need to be
   enabled by Lyra sales.)
2. **IPN rule (recommended, not required)** — *Paramétrage > Règles de notifications >* double-click
   *"URL de notification à la fin du paiement"*. Paste the settings' read-only **Notification (IPN) URL**
   into the **API REST** section (JSON) for TEST and PRODUCTION, tick automatic retry, and add the
   **"Ordre de paiement"** condition (for payment links the IPN is off by default). Lyra has no API to
   register this and discourages the per-request `ipnTargetUrl`, so this manual step is the only way to
   enable the IPN — but payments still settle by polling if it is skipped.
3. **Firewall** — if inbound traffic is filtered, allow Lyra's notification source range
   `194.50.38.0/24` (HTTPS/443).

## Card on file (subscriptions)

A Payment Request that belongs to a Subscription is sent with `formAction: REGISTER_PAY`, so paying it
also registers the buyer's card. One-off checkouts are unaffected and never leave a token behind.

Lyra returns the alias as `paymentMethodToken` on the transaction. It is recorded on the session
(`gateway_mandate_id`) and on the Customer, in the shared `Payment Gateways References` table that
Stripe and Stancer also use — which is what makes ERPNext offer an automatic payment.

Renewals are then charged server-to-server through `Charge/CreatePayment` with the token and
`formAction: SILENT`. These are merchant-initiated transactions: no hosted page, and no strong
authentication to fall back on, so a decline is final.

Lyra answers with the transaction itself, so a renewal settles in the same call: the Payment Entry is
booked and the Sales Invoice marked paid before the charge returns, without waiting on the IPN or the
reconciler. Each renewal still gets its own Payment Session Log and is refundable like any other Lyra
payment. The fee is not touched here — as with Stripe and Stancer, a v2 Payment Entry is booked gross
and the commission is taken out later by the payout.

This depends on ERPNext not overwriting the settled status: `get_immediate_payment_for_gateway` files
the request as `Pending` once the charge returns, and only skips that when the request has already
moved on — which a synchronous settle has.

If the shop is configured to register cards systematically, Lyra hands a `paymentMethodToken` back on
one-off payments too; only tokens from a subscription payment whose transaction is actually paid are
kept, so no customer ends up chargeable without having subscribed.

Managing saved cards from the customer portal (`Token/Get`, `Token/Cancel`) is not implemented yet.

## Other krypton platforms

The same integration serves PayZen and Systempay by changing **API Base URL**:

| Platform | API Base URL |
| --- | --- |
| Lyra Collect | `https://api.lyra.com` (default) |
| PayZen | `https://api.payzen.eu` |
| Systempay | `https://api.systempay.fr` |

## Testing

Lyra test cards: <https://docs.lyra.com/fr/rest/V4.0/api/kb/test_cards.html>.

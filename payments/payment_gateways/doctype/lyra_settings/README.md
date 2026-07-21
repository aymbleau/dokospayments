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

## Other krypton platforms

The same integration serves PayZen and Systempay by changing **API Base URL**:

| Platform | API Base URL |
| --- | --- |
| Lyra Collect | `https://api.lyra.com` (default) |
| PayZen | `https://api.payzen.eu` |
| Systempay | `https://api.systempay.fr` |

## Testing

Lyra test cards: <https://docs.lyra.com/fr/rest/V4.0/api/kb/test_cards.html>.

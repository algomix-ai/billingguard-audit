# Security

## Data boundary

BillingGuard Audit uses an allowlist while decoding Stripe-shaped input. It
retains billing identifiers, subscription status, plan and price identifiers,
seat quantities, prices, currencies, recurrence, coupon configuration, and
webhook endpoint configuration. Unknown fields are discarded before
reconciliation. Email addresses, names, phone numbers, postal addresses, card
data, tokens, and other customer PII are not retained or printed by the CLI.

The CLI reads local files and writes audit output to stdout. It does not send
audit data to a BillingGuard service or another external backend.

## Stripe access

The documented API-key path uses a restricted `rk_test_` or `rk_live_` key.
Every API request is an HTTPS `GET` to a Stripe list endpoint. The local Stripe
CLI path invokes only `stripe get` for the same read-only resources. The CLI
does not create, update, delete, refund, or otherwise mutate Stripe objects.

The implementation accepts a broad `sk_` key for compatibility and emits a
warning recommending an `rk_` restricted key. Keep broad keys out of local
shell history and CI configuration. Never place a key in an input file or
command-line argument.

## Reporting a concern

Please report security concerns privately to **support@algomix.jp**. Include a
short description, affected version, and reproducible steps. Do not include
live Stripe keys or customer data.

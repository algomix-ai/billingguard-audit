# Changelog

## 0.1.2 — 2026-12-22

- An unrelated active subscription no longer hides lost access. If the granted
  plan has known prices and the active subscription uses an unmapped one, the
  audit reports `PLAN_OR_SEAT_MISMATCH` (`HIGH`) and names the price, without
  claiming non-payment.
- Without price-to-plan evidence, customers with conflicting subscription
  history are combined into one `WARN` that asks for `--price-map` or
  `price_id`, instead of a silent `PASS`.
- A `past_due` subscription linked by `subscription_id`, or mapped to the same
  plan at another price, is now reported as `PAST_DUE_GRACE_PERIOD` plus
  `PLAN_OR_SEAT_MISMATCH` instead of `UNPAID_ACTIVE_DRIFT`.
- App rows and current subscriptions are now paired by one rule per customer:
  most exact price matches, then most plan or link matches, then fewest rows
  without a subscription, then fewest `HIGH` findings, then fewest unknown
  extra-seat amounts, then the smallest known extra-seat leak. Findings are counted
  per app row, before those that share a cause are combined, so the reported number
  of `HIGH` findings is not guaranteed to be the minimum. The pairing is exact for
  up to 100 rows and 100 subscription items per customer, and input order or the
  names of IDs do not change its status, counts or leak totals. Larger customers
  may be approximated, which can add avoidable findings but keeps the unpaid count.
- Where the pairing is exact, a subscription without an amount is no longer
  preferred over one with a known amount when both fit equally well. This also
  applies to ended subscriptions that describe an unpaid row.
- Active prices missing from the price map are combined into one `HIGH` finding
  that names them, unless the customer's own data points to the problem.
- A subscription item listed twice, as in overlapping exports, is counted once.
  If the records of a subscription disagree, an item counts as current only when
  every copy has it with the same customer, price and plan, with the least
  favourable status and the lowest quantity. The report is then at least `WARN`,
  also from `reconcile_billing`, and a warning lists the subscriptions, says that
  their result may be incomplete and asks for a new export in one run.
- Webhook signing secrets (`whsec_...`) are refused as IDs, including `si_...`
  item IDs, and as plan names, like API keys.
- An app row with neither `plan_key` nor `price_id` is no longer a silent `PASS`
  when the customer also has a past or overdue subscription at another price.
  These customers are combined into one `WARN` that asks for `plan_key` or
  `price_id`. Returning at the same price, or to the same mapped plan, is still
  `PASS`.
- A past subscription is counted for one entitlement only, so its amount is no
  longer doubled. Entitlements without evidence for a price, and price IDs listed
  with conflicting amounts, are reported with an unknown amount, not a guess.
- `--price-map` accepts inline JSON as well as a file path, and explains invalid
  values without repeating them.
- Price IDs with quotation marks or other punctuation are quoted and escaped in
  text output and descriptions, so one ID always reads as one. JSON `price_id`
  fields keep the exact value.
- Custom price IDs may contain spaces, `/`, `:` and Japanese in JSON, CSV,
  `--price-map` and reports.
- README documents `past_due` matching and when to supply `--price-map`.

## 0.1.1 — 2026-12-22

- Added `--live` for `--stripe-cli` (which defaults to sandbox/test mode) and
  report the audited mode in text and JSON output.
- `past_due` subscriptions are now reported as `PAST_DUE_GRACE_PERIOD` with a
  `WARN` status during Stripe's payment-retry window instead of as revenue leak.
- Accept legacy `plan_...` and custom price IDs in price maps and snapshots.
- Clearer errors: HTTP 403 responses name the four required read-only Stripe
  permissions, and malformed `--app-state` CSV files report the failing row.
- Safer nightly GitHub Actions template: entitlements are exported at runtime
  into `$RUNNER_TEMP` (never committed), and only an aggregate summary is
  printed to CI logs.
- Hosted snapshot API now requires admin authentication and caches the
  synthetic demo audit.
- Honest landing page and docs: the web demo is a server-side audit of
  synthetic data, the Stripe Dashboard Embedded App and hosted plans are marked
  early access, and privacy wording notes that reports retain Stripe billing IDs.
- README documents required permissions, `--live`, `past_due` behavior and
  known limitations.
- Added PyPI `Repository` and `Issues` project URLs.

## 0.1.0 — 2026-12-20

Initial public release of the BillingGuard Audit CLI.

- Added local, read-only Stripe subscription, price, coupon, and webhook audits.
- Added reconciliation for entitlement drift, plan and seat mismatches, webhook
  health issues, and pricing or coupon hazards.
- Added English and Japanese CLI output, demo data, JSON and CSV inputs, and
  `--fail-on-drift` for CI use.
- Added reusable SQL, TypeScript, nightly check, and PyPI release templates.

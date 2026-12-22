# Changelog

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

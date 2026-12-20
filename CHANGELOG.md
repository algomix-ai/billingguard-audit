# Changelog

## 0.1.0 — 2026-12-20

Initial public release of the BillingGuard Audit CLI.

- Added local, read-only Stripe subscription, price, coupon, and webhook audits.
- Added reconciliation for entitlement drift, plan and seat mismatches, webhook
  health issues, and pricing or coupon hazards.
- Added English and Japanese CLI output, demo data, JSON and CSV inputs, and
  `--fail-on-drift` for CI use.
- Added reusable SQL, TypeScript, nightly check, and PyPI release templates.

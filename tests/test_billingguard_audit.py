"""Offline checks for the public CLI and its read-only Stripe clients."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

from billingguard import cli
from billingguard.models import AppEntitlementRecord, StripeCouponRecord
from billingguard.stripe_client import StripeCLIClient, StripeClient


class BillingGuardAuditTests(unittest.TestCase):
    def audit(self, *args, expected=0):
        with redirect_stdout(io.StringIO()) as output:
            status = cli.main([*args, "--format", "json"])
        self.assertEqual(status, expected)
        return json.loads(output.getvalue())

    def test_decode_discards_unknown_fields_even_in_expanded_objects(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "stripe.json"
            path.write_text(json.dumps({
                "customer": {"id": "cus_1", "email": "discard@example.invalid", "metadata": {"id": "hidden"}},
                "card": {"last4": "1234"}, "unknown": True,
            }), encoding="utf-8")
            self.assertEqual(cli._read(path), {"customer": {"id": "cus_1"}})

    def test_stripe_only_checks_configuration_without_assuming_missing_access(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "stripe.json"
            path.write_text(json.dumps({
                "subscriptions": [{"id": "sub_20261220123456", "customer": "cus_1", "status": "active"}],
                "webhook_endpoints": [{"id": "we_1", "status": "disabled", "enabled_events": ["*"]}],
                "prices": [{"id": "price_1", "unit_amount": 0}],
                "coupons": [{"id": "SUMMER 20261220123456", "percent_off": 100}],
            }), encoding="utf-8")
            report = self.audit("--stripe-snapshot", str(path))
        self.assertEqual((report["subscription_count"], report["entitlement_count"]), (1, 0))
        self.assertEqual(report["category_counts"]["PAID_INACTIVE_DRIFT"], 0)
        self.assertCountEqual([f["endpoint_id"] or f["price_id"] or f["coupon_id"] for f in report["findings"]],
                              ["we_1", "price_1", "SUMMER 20261220123456"])
        self.assertRegex(" ".join(report["warnings"]).lower(), r"skipped.*entitlement.*--app-state")

    def test_custom_plans_and_identifier_safety(self):
        plan = "Pro / 年間 20261220123456"
        self.assertEqual(AppEntitlementRecord("cus_1", "active", plan).plan_key, plan)
        with self.assertRaises(ValueError):
            AppEntitlementRecord("cus_1", "active", "plan sk_test_example")
        with self.assertRaises(ValueError):
            StripeCouponRecord("rk_live_example", True, 100)
        with self.assertRaises(ValueError):
            StripeCouponRecord("promo\nforged", True, 100)

    def test_demo_reconciles_access_and_fails_on_drift(self):
        self.assertEqual(cli._parser().prog, "billingguard-audit")
        report = self.audit("--demo", "--fail-on-drift", expected=2)
        counts = report["category_counts"]
        self.assertEqual(counts["UNPAID_ACTIVE_DRIFT"], 1)
        self.assertEqual(counts["PAID_INACTIVE_DRIFT"], 1)
        self.assertEqual(counts["PLAN_OR_SEAT_MISMATCH"], 1)
        self.assertEqual(report["estimated_monthly_leak_by_currency"], {"usd": 7200})

    def test_clients_only_get_stripe_lists(self):
        paths = ["/v1/subscriptions", "/v1/webhook_endpoints", "/v1/prices", "/v1/coupons"]
        commands, requests = [], []

        def run(command, **kwargs):
            commands.append(command[:3])
            return SimpleNamespace(returncode=0, stdout='{"data": []}')

        def open_page(request, timeout):
            url = urlsplit(request.full_url)
            requests.append((request.get_method(), url.scheme, url.netloc, url.path))
            return io.BytesIO(b'{"data": []}')

        StripeCLIClient(runner=run).snapshot()
        StripeClient("rk_test_example", opener=open_page).snapshot()
        self.assertCountEqual(commands, [["stripe", "get", path] for path in paths])
        self.assertCountEqual(requests, [("GET", "https", "api.stripe.com", path) for path in paths])


if __name__ == "__main__":
    unittest.main()

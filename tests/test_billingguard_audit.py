"""Offline checks for the public CLI and its read-only Stripe clients."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

from billingguard import cli
from billingguard.models import AppEntitlementRecord, StripeCouponRecord, StripePriceRecord, price_identifier
from billingguard.reconciler import reconcile_billing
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
        self.assertEqual(counts["PAST_DUE_GRACE_PERIOD"], 1)
        self.assertEqual(report["estimated_monthly_leak_by_currency"], {"usd": 7200})
        self.assertEqual(report["mode"], "demo")

    def test_legacy_and_custom_price_ids_with_past_due_grace(self):
        for price_id in ("plan_LegacyGold", "gold-monthly", "price_123"):
            self.assertEqual(StripePriceRecord(price_id, True, 100, "usd").price_id, price_id)
        for unsafe in ("sk_live_example", "rk_test_example", "ops@example.invalid", "gold monthly", ""):
            with self.assertRaises(ValueError):
                price_identifier(unsafe)
        with tempfile.TemporaryDirectory() as directory:
            snapshot, app, mapping = (Path(directory) / name for name in ("stripe.json", "app.json", "map.json"))
            snapshot.write_text(json.dumps({
                "subscriptions": [
                    {"id": "sub_1", "customer": "cus_1", "status": "active", "price_id": "plan_LegacyGold"},
                    {"id": "sub_2", "customer": "cus_2", "status": "active", "price_id": "gold-monthly"},
                    {"id": "sub_3", "customer": "cus_3", "status": "past_due", "price_id": "price_123",
                     "unit_amount": 900, "currency": "usd"},
                ],
                "prices": [{"id": "plan_LegacyGold", "unit_amount": 900, "currency": "usd"},
                           {"id": "gold-monthly", "unit_amount": 900, "currency": "usd"}],
            }), encoding="utf-8")
            mapping.write_text('{"plan_LegacyGold": "gold", "gold-monthly": "gold", "price_123": "gold"}',
                               encoding="utf-8")
            app.write_text(json.dumps([
                {"customer_id": "cus_1", "status": "active", "plan_key": "gold", "price_id": "plan_LegacyGold"},
                {"customer_id": "cus_2", "status": "active", "plan_key": "gold", "price_id": "gold-monthly"},
                {"customer_id": "cus_3", "status": "active", "plan_key": "gold"},
            ]), encoding="utf-8")
            report = self.audit("--stripe-snapshot", str(snapshot), "--price-map", str(mapping),
                                "--app-state", str(app), "--fail-on-drift")
        self.assertEqual((report["status"], report["mode"]), ("WARN", "snapshot"))
        self.assertEqual([f["category"] for f in report["findings"]], ["PAST_DUE_GRACE_PERIOD"])
        self.assertEqual(report["estimated_monthly_leak_by_currency"], {})

    def test_past_due_grace_covers_only_the_matching_plan_and_paid_seats(self):
        addon = dict(id="sub_addon", customer="cus_1", status="past_due", price_id="price_addon",
                     unit_amount=500, currency="usd")
        canceled = dict(id="sub_pro", customer="cus_1", status="canceled", price_id="price_pro",
                        unit_amount=1000, currency="usd")
        pro = dict(canceled, status="past_due")
        app = dict(customer_id="cus_1", status="active", plan_key="pro")
        mapping = {"price_pro": "pro"}
        unpaid = [("UNPAID_ACTIVE_DRIFT", "CRITICAL", "sub_pro", 1000)]
        grace = ("PAST_DUE_GRACE_PERIOD", "MEDIUM", "sub_pro", 0)
        for name, subscriptions, entitlement, prices, expected in (
            ("unmapped add-on", [addon, canceled], app, mapping, unpaid),
            ("mapped add-on", [addon, canceled], app, dict(mapping, price_addon="addon"), unpaid),
            ("explicit price", [addon, canceled], dict(app, plan_key="", price_id="price_pro"), {}, unpaid),
            ("add-on beside past_due plan", [addon, pro], app, mapping, [grace]),
            ("extra seats", [pro], dict(app, seats=100), mapping,
             [grace, ("PLAN_OR_SEAT_MISMATCH", "HIGH", "sub_pro", 99000)]),
            ("unused seats", [dict(pro, quantity=3)], dict(app, seats=1), mapping,
             [grace, ("PLAN_OR_SEAT_MISMATCH", "MEDIUM", "sub_pro", 0)]),
        ):
            with self.subTest(name):
                report = reconcile_billing(subscriptions, [entitlement], price_to_plan=prices)
                self.assertEqual([(f.category, f.severity, f.subscription_id, f.estimated_monthly_leak_cents)
                                  for f in report.findings], expected)
                failed = any(severity in ("HIGH", "CRITICAL") for _, severity, _, _ in expected)
                self.assertEqual(report.status, "FAIL" if failed else "WARN")

    def test_csv_errors_name_row_and_field_without_echoing_values(self):
        with tempfile.TemporaryDirectory() as directory:
            snapshot, app = Path(directory) / "stripe.json", Path(directory) / "app.csv"
            snapshot.write_text('{"subscriptions": []}', encoding="utf-8")
            app.write_text("customer_id,status,seats\ncus_1,active,1\ncus_2,active,ops@example.invalid\n",
                           encoding="utf-8")
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors:
                status = cli.main(["--stripe-snapshot", str(snapshot), "--app-state", str(app)])
        self.assertEqual(status, 1)
        self.assertIn("row 3", errors.getvalue())
        self.assertIn("seats", errors.getvalue())
        self.assertNotIn("ops@", errors.getvalue())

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

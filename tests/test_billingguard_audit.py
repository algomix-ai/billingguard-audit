"""Offline checks for the public CLI and its read-only Stripe clients."""

import io
import itertools
import json
import random
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

from billingguard import cli, reconciler
from billingguard.models import (
    AppEntitlementRecord, StripeCouponRecord, StripePriceRecord, price_identifier, subscription_records,
)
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
        with self.assertRaisesRegex(ValueError, "^Invalid item_id$"):
            list(subscription_records([{"id": "sub_1", "customer": "cus_1", "status": "active", "items": {
                "data": [{"id": "si_whsec_example", "price": {"id": "a"}}]}}]))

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
        for unsafe in ("sk_live_example", "gold rk_test_example", "whsec_example", "ops@example.invalid", "gold\nmonthly",
                       "gold\x1b[31m", "x" * 256, " ", ""):
            with self.subTest(unsafe), self.assertRaises(ValueError):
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

    def test_custom_price_ids_work_in_every_input_and_report(self):
        price_ids = ["gold monthly", "gold/2024", "gold:v2", "ゴールド月額", "ゴールド　年額"]
        with tempfile.TemporaryDirectory() as directory:
            snapshot, app, mapping = (Path(directory) / name for name in ("stripe.json", "app.csv", "map.json"))
            snapshot.write_text(json.dumps({
                "subscriptions": [{"id": f"sub_{n}", "customer": f"cus_{n}", "status": "active", "price_id": price_id}
                                  for n, price_id in enumerate(price_ids)],
                "prices": [{"id": price_id, "unit_amount": 900, "currency": "usd"} for price_id in price_ids],
            }), encoding="utf-8")
            mapping.write_text(json.dumps(dict.fromkeys(price_ids, "gold")), encoding="utf-8")
            args = ("--stripe-snapshot", str(snapshot), "--price-map", str(mapping), "--app-state", str(app))
            for seats, status in ((1, "PASS"), (2, "FAIL")):
                app.write_text("customer_id,status,plan_key,price_id,seats\n" + "".join(
                    f"cus_{n},active,gold,{price_id},{seats}\n" for n, price_id in enumerate(price_ids)
                ), encoding="utf-8")
                report = self.audit(*args)
                self.assertEqual(report["status"], status)
            self.assertEqual([f["price_id"] for f in report["findings"]], price_ids)
            # A console that cannot encode Japanese still gets the whole report.
            for encoding, form in (("utf-8", "text"), ("ascii", "text"), ("ascii", "json")):
                with self.subTest(encoding=encoding, form=form):
                    raw = io.BytesIO()
                    with redirect_stdout(io.TextIOWrapper(raw, encoding=encoding)) as output:
                        self.assertEqual(cli.main([*args, "--format", form]), 0)
                        output.flush()
                    text = raw.getvalue().decode(encoding)
                    if form == "json":
                        self.assertEqual([f["price_id"] for f in json.loads(text)["findings"]], price_ids)
                    else:
                        for price_id in price_ids:
                            self.assertIn(price_id.encode(encoding, "backslashreplace").decode(encoding), text)

    def test_unrelated_active_subscription_does_not_hide_lost_access(self):
        canceled = dict(id="sub_z", customer="cus_1", status="canceled", price_id="price_pro")
        addon = dict(id="sub_a", customer="cus_1", status="active", price_id="price_addon")
        app = dict(customer_id="cus_1", status="active", plan_key="pro")
        mapping = {"price_pro": "pro"}
        mismatch = ("PLAN_OR_SEAT_MISMATCH", "HIGH", "price_addon")
        unsure = ("PLAN_OR_SEAT_MISMATCH", "MEDIUM", "price_addon")
        for name, subscriptions, apps, prices, expected in (
            ("mapped plan", [canceled, addon], [app], mapping, [mismatch]),
            ("no history", [addon], [app], mapping, [mismatch]),
            ("no map", [canceled, addon], [app], {}, [unsure]),
            ("no map, overdue plan", [dict(canceled, status="past_due"), addon], [app], {}, [unsure]),
            ("app price", [canceled, addon], [dict(app, price_id="price_pro")], {}, [mismatch]),
            ("app price matches", [canceled, addon], [dict(app, price_id="price_addon")], mapping, []),
            ("linked", [canceled, addon], [dict(app, subscription_id="sub_a")], mapping, []),
            ("renewed", [canceled, dict(addon, price_id="price_pro")], [app], {}, []),
            ("no conflicting history", [addon], [app], {}, []),
            # The add-on belongs to its own row, whichever row or subscription comes first.
            ("claimed add-on", [canceled, addon], [app, dict(app, plan_key="zz")], dict(mapping, price_addon="zz"),
             [("UNPAID_ACTIVE_DRIFT", "CRITICAL", "price_pro")]),
        ):
            for order in (1, -1):
                with self.subTest(name, order=order):
                    report = reconcile_billing(subscriptions[::order], apps[::order], price_to_plan=prices)
                    self.assertEqual([(f.category, f.severity, f.price_id) for f in report.findings], expected)
                    if expected == [mismatch]:
                        self.assertIn("cannot be tied", report.findings[0].description_en)
                        self.assertIn("price_addon", report.findings[0].description_en)
                    elif expected == [unsure]:
                        self.assertIn("--price-map", report.findings[0].action_en)
                        self.assertIn("price_id", report.findings[0].action_en)

        # Many customers with the same doubt share one line; ordinary customers add none.
        rows, apps = [], []
        for n in range(3000):
            customer = f"cus_{n}"
            rows.append(dict(addon, id=f"sub_a{n}", customer=customer, price_id=f"price_{n}"))
            apps.append(dict(app, customer_id=customer))
            if n % 3 == 0:
                rows.append(dict(canceled, id=f"sub_z{n}", customer=customer))
        report = reconcile_billing(rows, apps)
        self.assertEqual((report.status, len(report.findings)), ("WARN", 1))
        self.assertIn("1000 customers", report.findings[0].description_en)

    def test_past_due_after_a_price_change_keeps_grace(self):
        moved = dict(id="sub_a", customer="cus_1", status="past_due", price_id="price_y")
        app = dict(customer_id="cus_1", status="active", plan_key="pro", price_id="price_pro")
        linked = dict(app, subscription_id="sub_a")
        mapping = {"price_pro": "pro", "price_y": "pro"}
        for name, entitlement, prices in (
            ("link and plan", linked, mapping), ("link only", linked, {"price_pro": "pro"}),
            ("plan only", app, mapping),
        ):
            with self.subTest(name):
                report = reconcile_billing([moved], [entitlement], price_to_plan=prices)
                self.assertEqual([(f.category, f.severity) for f in report.findings],
                                 [("PAST_DUE_GRACE_PERIOD", "MEDIUM"), ("PLAN_OR_SEAT_MISMATCH", "HIGH")])
        # Without either proof it is still another product.
        report = reconcile_billing([moved], [app], price_to_plan={"price_pro": "pro"})
        self.assertEqual([f.category for f in report.findings], ["UNPAID_ACTIVE_DRIFT"])

    def outcomes(self, subscriptions, apps, mapping=None, prices=()):
        """Findings as (category, subscription, price, leak), checked to be the same for every input order."""
        reports = [
            reconcile_billing(subs, rows, prices=catalog, price_to_plan=mapping).findings
            for subs in itertools.permutations(subscriptions) for rows in itertools.permutations(apps)
            for catalog in itertools.permutations(prices)
        ]
        for findings in reports:
            self.assertEqual(findings, reports[0])
        return [(f.category, f.subscription_id, f.price_id, f.estimated_monthly_leak_cents) for f in reports[0]]

    def test_exact_evidence_for_any_row_comes_before_weaker_evidence(self):
        app = dict(customer_id="cus_1", status="active")
        grace, mismatch = "PAST_DUE_GRACE_PERIOD", "PLAN_OR_SEAT_MISMATCH"

        def sub(name, price, status="active"):
            return dict(id=name, customer="cus_1", status=status, price_id=price)

        # The names swap which price sorts first.
        for addon, year in (("addon", "year"), ("year", "addon")):
            linked = [dict(app, subscription_id="sub_x", price_id="month"), dict(app, price_id=addon)]
            for status, expected in (
                ("active", [(mismatch, "sub_x", year, 0)]),
                ("past_due", [(grace, "sub_x", year, 0), (mismatch, "sub_x", year, 0), (grace, "sub_x", addon, 0)]),
            ):
                with self.subTest("linked row", status=status, year=year):
                    items = [sub("sub_x", addon, status), sub("sub_x", year, status)]
                    self.assertEqual(self.outcomes(items, linked), expected)
            with self.subTest("plan row", year=year):
                self.assertEqual(self.outcomes(
                    [sub("sub_a", addon), sub("sub_b", year, "past_due")],
                    [dict(app, price_id=year), dict(app, plan_key="pro")], {addon: "pro", year: "pro"},
                ), [(grace, "sub_b", year, 0)])
        # A price row moves to an equal subscription when a linked row needs the first one.
        self.assertEqual(self.outcomes(
            [sub("sub_a", "x"), sub("sub_a", "y"), sub("sub_b", "x"), sub("sub_b", "z")],
            [dict(app, price_id="x"), dict(app, price_id="y"), dict(app, subscription_id="sub_a"),
             dict(app, subscription_id="sub_b")],
        ), [])
        # Between equal matches, seats decide, not the price name.
        for one, two in (("a", "b"), ("b", "a")):
            self.assertEqual(self.outcomes(
                [dict(sub("sub_a", one), quantity=1), dict(sub("sub_a", two), quantity=2)],
                [dict(app, plan_key="pro"), dict(app, plan_key="pro", seats=2)], {"a": "pro", "b": "pro"},
            ), [])

    def test_row_without_plan_or_price_is_not_verified_by_another_product(self):
        rows, apps = [], []
        for n in range(3):
            rows += [dict(id=f"sub_a{n}", customer=f"cus_{n}", status="active", price_id="addon"),
                     dict(id=f"sub_p{n}", customer=f"cus_{n}", status="canceled", price_id="pro")]
            apps.append(dict(customer_id=f"cus_{n}", status="active"))
        for mapping in ({}, {"pro": "pro"}, {"pro": "pro", "addon": "addon"}):
            with self.subTest(mapping=mapping):
                report = reconcile_billing(rows, apps, price_to_plan=mapping)
                self.assertEqual((report.status, len(report.findings)), ("WARN", 1))
                self.assertIn("3 customers", report.findings[0].description_en)
                for action in (report.findings[0].action_en, report.findings[0].action_ja):
                    self.assertRegex(action, "plan_key.*price_id")
        returned = [dict(row, price_id="pro") for row in rows]
        for name, subscriptions, mapping in (
            ("no history", rows[::2], {}), ("same price", returned, {}),
            ("same plan", rows, {"pro": "pro", "addon": "pro"}),
        ):
            with self.subTest(name):
                self.assertEqual(reconcile_billing(subscriptions, apps, price_to_plan=mapping).status, "PASS")

    def test_past_subscription_is_counted_once_for_the_row_it_fits(self):
        canceled = dict(id="sub_p", customer="cus_1", status="canceled", price_id="pro",
                        unit_amount=1000, currency="usd")
        app = dict(customer_id="cus_1", status="active")
        unpaid = "UNPAID_ACTIVE_DRIFT"
        # "alpha" sorts before "pro", and "team" after it.
        for other in ("alpha", "team"):
            with self.subTest(other):
                self.assertCountEqual(
                    self.outcomes([canceled], [dict(app, plan_key="pro"), dict(app, plan_key=other)], {"pro": "pro"}),
                    [(unpaid, "sub_p", "pro", 1000), (unpaid, "", "", None)])

    def test_conflicting_catalog_amounts_are_reported_as_unknown(self):
        apps = [dict(customer_id="cus_1", status="active", price_id="pro")]
        price = dict(id="pro", unit_amount=1000, currency="usd")
        for name, prices, leak in (
            ("conflict", [price, dict(price, unit_amount=2000)], None),
            ("same amount", [price, dict(price)], 1000),
        ):
            with self.subTest(name):
                self.assertEqual(self.outcomes([], apps, prices=prices), [("UNPAID_ACTIVE_DRIFT", "", "pro", leak)])

    @staticmethod
    def best_result(subs, rows, mapping, amounts):
        """The documented objective, tried on every allocation: (exact, related, unpaid, HIGH, leak, other)."""
        plans = [mapping.get(sub["price_id"], "") for sub in subs]
        live = [sub["status"] == "active" for sub in subs]

        def pair(row, n):
            sub, plan, price, link = subs[n], plans[n], row.get("price_id"), row.get("subscription_id")
            wanted = row.get("plan_key") or mapping.get(price, "")
            exact, related = price == sub["price_id"], bool(link or wanted and wanted == plan)
            other_plan = bool(plan and wanted and plan != wanted)
            if sub["status"] == "canceled" or link not in (None, sub["id"]):
                return None
            if not live[n] and not link and (other_plan or not (exact or related) and (
                    price or wanted in mapping.values())):
                return None
            extra = row["seats"] - sub["quantity"]
            unproven = live[n] and not (exact or related)
            high = (other_plan or bool(price and not exact) or extra > 0
                    or unproven and not plan and wanted in mapping.values())
            doubt = unproven and not high and any(
                old["price_id"] != sub["price_id"] and not (plan and plan == plans[m])
                for m, old in enumerate(subs) if not live[m])
            return (-exact, -related, 0, high - live[n], max(0, extra) * amounts[sub["price_id"]],
                    (not live[n]) + doubt + (extra < 0 and not high))

        def results(n, free):
            if n == len(rows):
                yield (0, 0, 0, sum(live), 0, 0)
                return
            for choice in (None, *free):
                score = (0, 0, 1, 0, 0, 0) if choice is None else pair(rows[n], choice)
                if score:
                    for rest in results(n + 1, free - {choice}):
                        yield tuple(map(sum, zip(score, rest)))

        return min(results(0, frozenset(range(len(subs)))))

    def test_allocation_is_the_best_of_all_and_ignores_names_and_order(self):
        rng = random.Random(20261222)
        prices = ["a", "b", "c", "d"]
        amounts = {"a": 700, "b": 1000, "c": 1000, "d": 2500}

        def audit(subs, rows, mapping, names):
            report = reconcile_billing(
                [dict(sub, price_id=names[sub["price_id"]]) for sub in subs],
                [dict(row, price_id=names[row["price_id"]]) if "price_id" in row else row for row in rows],
                prices=[dict(id=names[price], unit_amount=amounts[price], currency="usd") for price in prices],
                price_to_plan={names[price]: plan for price, plan in mapping.items()})
            counts = report.category_counts
            return report, (report.status, counts["UNPAID_ACTIVE_DRIFT"], counts["PAID_INACTIVE_DRIFT"],
                            sum(f.severity == "HIGH" for f in report.findings),
                            report.estimated_monthly_leak_by_currency)

        same = dict(zip(prices, prices))
        for case in range(800):
            mapping = {price: rng.choice("AB") for price in prices if rng.random() < 0.6}
            subs = [dict(id=f"sub_{n}", customer="cus_1", status=status, price_id=price, quantity=rng.randint(1, 3))
                    for n in range(rng.randint(1, 3))
                    for status in [rng.choice(("active", "active", "past_due", "canceled"))]
                    for price in rng.sample(prices, rng.choice((1, 1, 2)))][:4]
            rows = [dict(customer_id="cus_1", status="active", seats=rng.randint(1, 3), **rng.choice((
                {}, {"plan_key": rng.choice("ABC")}, {"price_id": rng.choice(prices)},
                {"plan_key": rng.choice("ABC"), "price_id": rng.choice(prices)},
                {"subscription_id": rng.choice(subs)["id"]},
                {"subscription_id": rng.choice(subs)["id"], "price_id": rng.choice(prices)},
            ))) for _ in range(rng.randint(1, 4))]
            report, result = audit(subs, rows, mapping, same)
            _, _, unpaid, high, leak, other = self.best_result(subs, rows, mapping, amounts)
            with self.subTest(case=case, subs=subs, rows=rows, mapping=mapping):
                self.assertEqual(result[:2], ("FAIL" if unpaid or high else "WARN" if other else "PASS", unpaid))
                self.assertEqual(leak, sum(f.estimated_monthly_leak_cents for f in report.findings
                                           if f.category == "PLAN_OR_SEAT_MISMATCH"))
                # Unmapped prices are one finding however many rows they affect.
                shared = any("cannot be tied" in f.description_en and "App seats" not in f.description_en
                             for f in report.findings)
                self.assertTrue(result[3] == high or shared and result[3] < high)
                names = dict(zip(prices, rng.sample(prices, 4)))
                renamed = [dict(sub, id=sub["id"].translate(str.maketrans("012", "201"))) for sub in subs]
                linked = [dict(row, subscription_id=row["subscription_id"].translate(str.maketrans("012", "201")))
                          if "subscription_id" in row else row for row in rows]
                rng.shuffle(renamed)
                rng.shuffle(linked)
                self.assertEqual(audit(renamed, linked, mapping, names)[1], result)
                # The approximation for very large customers never hides missing payment or access.
                with patch.object(reconciler, "EXACT_PAIRS", -1):
                    rough = audit(subs, rows, mapping, same)[1]
                self.assertEqual(rough[1], unpaid)
                self.assertGreaterEqual(rough[2], result[2])

    def test_allocation_finds_the_clean_result(self):
        def sub(name, price, quantity, status="active"):
            return dict(id=name, customer="cus_1", status=status, price_id=price, quantity=quantity,
                        unit_amount=1000, currency="usd")

        app = dict(customer_id="cus_1", status="active")
        report = reconcile_billing(
            [sub("sub_0", "pro", 1), sub("sub_1", "addon", 2, "past_due")],
            [dict(app, price_id="legacy", seats=1), dict(app, seats=2)], price_to_plan={"pro": "pro", "addon": "addon"})
        self.assertEqual(report.category_counts["UNPAID_ACTIVE_DRIFT"], 0)
        self.assertEqual(report.estimated_monthly_leak_by_currency, {})
        report = reconcile_billing(
            [sub("sub_0", "a", 1), sub("sub_1", "a", 2, "past_due")],
            [dict(app, price_id="a", seats=2), dict(app, plan_key="A", seats=1)], price_to_plan={"a": "A"})
        self.assertEqual((report.status, report.estimated_monthly_leak_by_currency), ("WARN", {}))
        for a, b in ("ab", "ba"):
            self.assertEqual(reconcile_billing(
                [sub("sub_0", a, 1), sub("sub_0", b, 1), sub("sub_2", a, 1), sub("sub_2", "c", 1), sub("sub_3", b, 3)],
                [dict(app, price_id=a, seats=1), dict(app, price_id=b, seats=1), dict(app, subscription_id="sub_0", seats=1),
                 dict(app, seats=3), dict(app, price_id="c", subscription_id="sub_2", seats=1)]).status, "PASS")

    def test_unknown_amount_does_not_beat_a_known_leak(self):
        app = dict(customer_id="cus_1", status="active", price_id="a")
        # The names swap which subscription sorts first.
        for priced, unpriced in (("sub_1", "sub_2"), ("sub_2", "sub_1")):
            for status, rows in (("active", [dict(app, seats=2), app]), ("canceled", [app])):
                with self.subTest(status=status, priced=priced):
                    subs = [dict(id=priced, customer="cus_1", status=status, price_id="a", unit_amount=1000, currency="usd"),
                            dict(id=unpriced, customer="cus_1", status=status, price_id="a")]
                    self.assertEqual([leak for *_, leak in self.outcomes(subs, rows)], [1000])

    def test_thousands_of_rows_for_one_customer(self):
        size = 3000
        subs = [dict(id=f"sub_{n}", customer="cus_1", status="active" if n % 3 else "past_due",
                     price_id=f"price_{n // 2}", quantity=n % 7 + 1) for n in range(size)]
        rows = [dict(customer_id="cus_1", status="active", seats=n % 7 + 1, **(
            {"subscription_id": f"sub_{n}"} if n % 5 == 0 else {"price_id": f"price_{n // 2}"})) for n in range(size)]
        for extra, expected in ((0, (0, 0)), (1, (1, 0)), (-1, (0, 1))):
            with self.subTest(extra=extra):
                app = rows + [dict(customer_id="cus_1", status="active", price_id="price_1")] * (extra > 0)
                report = reconcile_billing(subs, app[:-1] if extra < 0 else app)
                self.assertEqual((report.category_counts["UNPAID_ACTIVE_DRIFT"],
                                  report.category_counts["PAID_INACTIVE_DRIFT"]), expected)
                self.assertLess(report.elapsed_ms, 30_000)

    def test_repeated_subscriptions_count_once_and_disagreement_is_reported(self):
        app = dict(customer_id="cus_1", status="active", price_id="a")

        def flat(**changes):
            return dict(dict(id="sub_1", customer="cus_1", status="active", price_id="a", quantity=1,
                             unit_amount=3000, currency="usd"), **changes)

        def listed(*items):
            return dict(id="sub_1", customer="cus_1", status="active", items={"data": [
                dict(id=item, price={"id": price, "unit_amount": 3000, "currency": "usd"}, quantity=sum(quantity) or 1)
                for item, price, *quantity in items]})

        two = listed(("si_1", "a"), ("si_2", "a"))
        unpaid, locked, mismatch = "UNPAID_ACTIVE_DRIFT", "PAID_INACTIVE_DRIFT", "PLAN_OR_SEAT_MISMATCH"
        for name, subs, rows, expected, disputed in (
            ("flat rows", [flat(), flat()], [app, app], [unpaid], False),
            ("item lists", [two, two], [app] * 2, [], False),
            ("item list and flat row", [listed(("si_1", "a")), flat()], [app], [], False),
            ("status, with access", [flat(), flat(status="canceled")], [app], [unpaid], True),
            ("status, without access", [flat(), flat(status="canceled")], [], [], True),
            ("no conflict, without access", [flat(), flat()], [], [locked], False),
            ("item list and canceled flat rows",
             [listed(("si_1", "a"), ("si_2", "b")), flat(status="canceled"), flat(status="canceled", price_id="b")],
             [app, dict(app, price_id="b")], [unpaid, unpaid], True),
            ("repeat within a list", [listed(("si_1", "a"), ("si_1", "a"))], [app], [], False),
            ("conflict within a list", [listed(("si_1", "a", 1), ("si_1", "a", 3))], [dict(app, seats=3), app],
             [unpaid], True),
            ("other item ID", [listed(("si_1", "a")), listed(("si_2", "a"))], [app, app], [unpaid], True),
            ("other price for one item", [flat(id="si_1", subscription_id="sub_1"),
                                          flat(id="si_1", subscription_id="sub_1", price_id="b")],
             [app, dict(app, price_id="b")], [unpaid, unpaid], True),
            ("quantity", [flat(), flat(quantity=3)], [dict(app, seats=3)], [mismatch], True),
            # No price is in both copies, so neither counts as current.
            ("replaced item", [listed(("si_1", "a")), listed(("si_2", "b"))], [app], [unpaid], True),
            ("replaced item, two rows", [listed(("si_1", "a")), listed(("si_2", "b"))],
             [app, dict(app, price_id="b")], [unpaid, unpaid], True),
        ):
            for order in (1, -1):
                with self.subTest(name, order=order), tempfile.TemporaryDirectory() as directory:
                    snapshot, state = Path(directory) / "stripe.json", Path(directory) / "app.json"
                    snapshot.write_text(json.dumps({"subscriptions": subs[::order]}), encoding="utf-8")
                    state.write_text(json.dumps(rows), encoding="utf-8")
                    report = self.audit("--stripe-snapshot", str(snapshot), "--app-state", str(state))
                    self.assertEqual([f["category"] for f in report["findings"]], expected)
                    self.assertEqual(report["subscription_count"], 1)
                    self.assertEqual(["conflicting records: sub_1." in warning for warning in report["warnings"]],
                                     [True] * disputed)
                    self.assertEqual(report["status"], "FAIL" if expected else "WARN" if disputed else "PASS")
                    library = reconcile_billing(subs[::order], rows)
                    self.assertEqual((library.status, library.estimated_monthly_leak_by_currency),
                                     (report["status"], report["estimated_monthly_leak_by_currency"]))
                    if name == "item list and canceled flat rows":
                        self.assertEqual(library.estimated_monthly_leak_by_currency, {"usd": 6000})

    def test_price_id_with_quotation_marks_reads_as_one_id(self):
        price_ids = ['gold", "silver', "gold」「silver", "gold、silver"]
        shown = ['"gold\\", \\"silver"', '"gold」「silver"', '"gold、silver"']
        with tempfile.TemporaryDirectory() as directory:
            snapshot, app = Path(directory) / "stripe.json", Path(directory) / "app.json"
            for price_id, text in zip(price_ids, shown):
                snapshot.write_text(json.dumps({"subscriptions": [
                    {"id": "sub_1", "customer": "cus_1", "status": "active", "price_id": price_id},
                ]}), encoding="utf-8")
                app.write_text('[{"customer_id": "cus_1", "status": "active", "price_id": "pro"}]', encoding="utf-8")
                args = ("--stripe-snapshot", str(snapshot), "--app-state", str(app))
                self.assertEqual(self.audit(*args)["findings"][0]["price_id"], price_id)
                for locale in ("en", "ja"):
                    with self.subTest(price_id, locale=locale), redirect_stdout(io.StringIO()) as output:
                        self.assertEqual(cli.main([*args, "--locale", locale]), 0)
                        # Once in the heading and once in the description.
                        self.assertEqual(output.getvalue().count(text), 2)
                        self.assertNotIn('"gold", "silver"', output.getvalue())

    def test_price_map_accepts_inline_json_and_explains_errors_safely(self):
        with tempfile.TemporaryDirectory() as directory:
            snapshot, mapping = Path(directory) / "stripe.json", Path(directory) / "map.json"
            snapshot.write_text('{"subscriptions": [], "prices": [{"id": "price_basic", "unit_amount": 0}]}',
                                encoding="utf-8")
            args = ("--stripe-snapshot", str(snapshot), "--price-map")
            inline = '{"price_basic":"free"}'
            mapping.write_text(inline, encoding="utf-8")
            for value in (inline, str(mapping)):
                self.assertEqual(self.audit(*args, value)["status"], "PASS")
            secret = "sk_live_example"
            for value, hint in ((secret, "neither"), ("", "neither"), ('{"%s"' % secret, "invalid JSON"),
                                ('{"%s":"pro"}' % secret, "entry 1"), ('{"price_1":["%s"]}' % secret, "entry 1"),
                                ('{"whsec_example":"pro"}', "entry 1"), ('{"price_1":"whsec_example"}', "entry 1")):
                with self.subTest(value), redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(cli.main([*args, value]), 1)
                    self.assertIn("--price-map", errors.getvalue())
                    self.assertIn(hint, errors.getvalue())
                    self.assertNotIn(secret, errors.getvalue())
                    self.assertNotIn("whsec_", errors.getvalue())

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

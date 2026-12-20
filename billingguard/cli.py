"""Local BillingGuard audit CLI. No raw inputs, URLs or key values in diagnostics."""

import argparse
import csv
import json
import os
import sys
from dataclasses import replace
from pathlib import Path
from time import perf_counter

from .models import AppEntitlementRecord, billing_fields, identifier
from .reconciler import reconcile_billing
from .stripe_client import StripeCLIClient, StripeClient, StripeError


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse's default diagnostic echoes invalid options, possibly a pasted key.
        self.print_usage(sys.stderr)
        self.exit(1, "Invalid arguments. See --help. Supply keys via environment variables only.\n")


def _parser():
    parser = _Parser(
        prog="billingguard-audit", allow_abbrev=False,
        description="Audit Stripe billing and application access locally (read-only).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""App JSON arrays or CSV rows require customer_id and status. Optional fields are
plan_key, price_id, seats, subscription_id and is_paid.
Stripe snapshots contain subscriptions, webhook_endpoints, prices and coupons arrays.
Supply Stripe list objects or flat subscriptions with subscription_id, customer_id,
status, price_id, quantity, unit_amount, currency and interval. Mark free prices
with is_free=true or map their IDs to "free".
For webhook correlation supply failed_deliveries and total_deliveries in the snapshot.
Stripe's endpoint list does not include delivery counts. Amounts use Stripe minor units.
Exit codes are 0 for success, 1 for input or transport errors, 2 for FAIL with --fail-on-drift.""",
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--demo", action="store_true", help="Audit 1,000 synthetic subscriptions offline")
    source.add_argument("--stripe-snapshot", type=Path, metavar="JSON")
    source.add_argument("--stripe-key-env", metavar="ENV_NAME", help="Use a read-only rk_test_ or rk_live_ key")
    source.add_argument("--stripe-cli", action="store_true", help="Use the local authenticated Stripe CLI")
    parser.add_argument("--app-state", type=Path, metavar="JSON_OR_CSV",
                        help="Include application entitlements to check access drift")
    parser.add_argument("--price-map", type=Path, metavar="JSON", help='e.g. {"price_pro":"pro","price_basic":"free"}')
    parser.add_argument("--locale", choices=("en", "ja"), default="en")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--fail-on-drift", action="store_true")
    return parser


def _demo():
    subscriptions = []
    apps = []
    for i in range(1000):
        customer = f"cus_demo{i:04d}"
        subscriptions.append(dict(
            id=f"sub_demo{i:04d}", customer=customer, status="unpaid" if i == 0 else "active",
            price_id="price_pro", unit_amount=2400, currency="usd", quantity=1,
        ))
        apps.append(dict(customer_id=customer, status="inactive" if i == 1 else "active",
                         plan_key="pro", seats=3 if i == 2 else 1))
    return dict(
        subscriptions=subscriptions, app_entitlements=apps, price_to_plan={"price_pro": "pro"},
        webhooks=[dict(id="we_demo", status="enabled", enabled_events=["*"],
                       total_deliveries=500, failed_deliveries=0)],
        prices=[dict(id="price_zero", active=True, unit_amount=0, currency="jpy")],
        coupons=[dict(id="demo100", valid=True, percent_off=100, max_redemptions=None)],
    )


def _read(path):
    with path.open(encoding="utf-8-sig") as stream:
        return json.load(stream, object_hook=billing_fields)


def _rows(value):
    if isinstance(value, dict) and not value.get("has_more"):
        value = value["data"]
    if not isinstance(value, list):
        raise ValueError("Expected a list")
    return value


def _apps(path):
    if path.suffix.lower() == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            fields = set(reader.fieldnames or ())
            if "status" not in fields or not fields.intersection(("customer", "customer_id", "stripe_customer_id")):
                raise ValueError("Invalid CSV headers")
            return [AppEntitlementRecord.from_dict(row) for row in reader]
    data = _read(path)
    if isinstance(data, dict):
        data = data.get("entitlements", data.get("app_entitlements", data))
    return [AppEntitlementRecord.from_dict(row) for row in _rows(data)]


def _snapshot(path):
    data = _read(path)
    if isinstance(data, list) or "data" in data:
        return dict(subscriptions=_rows(data))
    return dict(
        subscriptions=_rows(data["subscriptions"]),
        webhooks=_rows(data.get("webhook_endpoints", data.get("webhooks", []))),
        prices=_rows(data.get("prices", [])), coupons=_rows(data.get("coupons", [])),
    )


def _money(currency, amount):
    zero = {"bif", "clp", "djf", "gnf", "jpy", "kmf", "krw", "mga", "pyg",
            "rwf", "vnd", "vuv", "xaf", "xof", "xpf"}
    if currency in zero:
        return f"{currency.upper()} {amount:,}"
    digits = 3 if currency in {"bhd", "jod", "kwd", "omr", "tnd"} else 2
    whole, remainder = divmod(amount, 10 ** digits)
    return f"{currency.upper()} {whole:,}.{remainder:0{digits}d}"


def _print_text(report, ja, warnings):
    for warning in warnings:
        print(warning)
    print(report.summary_ja if ja else report.summary_en)
    print("  ".join(f"{key}={n}" for key, n in report.category_counts.items()))
    amounts = ", ".join(_money(c, n) for c, n in report.estimated_monthly_leak_by_currency.items())
    unknown = sum(f.estimated_monthly_leak_cents is None for f in report.findings)
    if unknown:
        note = f"金額不明 {unknown}件" if ja else f"{unknown} unpriced"
        amounts = f"{amounts} + {note}" if amounts else note
    print("推定月間漏れ額" if ja else "Estimated monthly leak", amounts or "0")
    print("実行時間" if ja else "Elapsed", report.elapsed_ms, "ms")
    for finding in report.findings:
        print(f"[{finding.severity}] {finding.category}", *filter(None, (
            finding.customer_id, finding.subscription_id, finding.price_id, finding.endpoint_id, finding.coupon_id,
        )))
        print(" ", finding.description_ja if ja else finding.description_en)
        print(" ", finding.action_ja if ja else finding.action_en)


def main(argv=None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.demo and (args.app_state or args.price_map):
        parser.error("Incompatible demo input")
    start = perf_counter()
    warnings = []
    ja = args.locale == "ja"
    try:
        if args.demo:
            inputs = _demo()
        else:
            apps = _apps(args.app_state) if args.app_state is not None else None
            mapping = {}
            if args.price_map:
                with args.price_map.open(encoding="utf-8-sig") as stream:
                    mapping = {identifier(k, "price_"): identifier(v) for k, v in json.load(stream).items()}
            if args.stripe_snapshot:
                inputs = _snapshot(args.stripe_snapshot)
            else:
                client = StripeCLIClient() if args.stripe_cli else StripeClient(os.environ.get(args.stripe_key_env, ""))
                warnings.extend(client.warnings)
                inputs = client.snapshot()
                warnings.append(
                    "Stripe の一覧には配信統計がないため、失敗率とサイレント障害の相関は未判定です。"
                    if ja else "Stripe lists omit delivery counts. Failure rate and silent failure correlation are unavailable."
                )
            if apps is None:
                warnings.append(
                    "--app-state が指定されていないため、アプリ権限のドリフト照合をスキップしました。"
                    if ja else "Skipped entitlement drift reconciliation because --app-state was not provided."
                )
            inputs.update(app_entitlements=apps, price_to_plan=mapping)
        report = reconcile_billing(**inputs)
    except StripeError as error:
        print(error, file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, AttributeError, csv.Error, RecursionError):
        print("入力ファイルと請求項目を確認してください。" if ja else
              "Check input files and billing fields. See --help.", file=sys.stderr)
        return 1
    report = replace(report, elapsed_ms=round((perf_counter() - start) * 1000, 3))
    if args.format == "json":
        print(json.dumps(dict(report.to_dict(), warnings=warnings), ensure_ascii=False, indent=2))
    else:
        _print_text(report, ja, warnings)
    return 2 if args.fail_on_drift and report.status == "FAIL" else 0


if __name__ == "__main__":
    raise SystemExit(main())

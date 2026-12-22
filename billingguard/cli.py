"""Local BillingGuard audit CLI. No raw inputs, URLs or key values in diagnostics."""

import argparse
import csv
import json
import os
import re
import sys
from dataclasses import replace
from pathlib import Path
from time import perf_counter

from .models import (
    AppEntitlementRecord, billing_fields, identifier, price_identifier, settle_subscriptions, subscription_records,
)
from .reconciler import quoted, reconcile_billing
from .stripe_client import BROAD_KEY_WARNING, SANDBOX_WARNING, StripeCLIClient, StripeClient, StripeError

_MODES = {
    "demo": ("DEMO (synthetic data)", "DEMO（合成データ）"),
    "snapshot": ("SNAPSHOT (local file)", "SNAPSHOT（ローカルファイル）"),
    "live": ("LIVE", "LIVE（本番モード）"),
    "sandbox": ("SANDBOX (Stripe CLI test mode)", "SANDBOX（Stripe CLI テストモード）"),
    "test": ("TEST (Stripe test-mode key)", "TEST（Stripe テストモードのキー）"),
}
_JA_WARNINGS = {
    BROAD_KEY_WARNING: "権限の広い Stripe キー（sk_）です。読み取り専用の制限付きキー（rk_test_ または rk_live_）を使ってください。",
    SANDBOX_WARNING: "Stripe CLI は SANDBOX（テスト）モードで実行中のため、本番の契約は監査されていません。"
                     "本番モードを監査するには --live を指定してください。",
}


class InputError(ValueError):
    """Safe diagnostic: names a row and field, never echoes a raw cell value."""

    def __init__(self, en, ja):
        super().__init__(en)
        self.ja = ja


def _reason(error):
    # Model errors are fixed phrases or "Invalid <field>"; anything else is withheld.
    message = str(error)
    return message if re.fullmatch(r"(?:Invalid|Expected) [A-Za-z_ -]{1,60}", message) else "Invalid value"


def _entitlement(row, en_where, ja_where):
    try:
        return AppEntitlementRecord.from_dict(row)
    except (ValueError, TypeError, AttributeError) as error:
        reason = _reason(error) if not isinstance(error, AttributeError) else "Expected an object"
        raise InputError(f"--app-state {en_where}: {reason}.", f"--app-state の{ja_where}: {reason}。") from None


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
Price IDs may be price_..., legacy plan_... or custom plan IDs, including spaces,
"/", ":" and Japanese. API keys, webhook signing secrets, control characters and "@" are rejected.
Without --price-map or price_id, customers with several prices may be unverifiable.
--price-map takes a JSON file or inline JSON such as '{"price_basic":"free"}'.
--stripe-cli audits the CLI's SANDBOX (test) mode unless --live is given. Reports always state the mode.
For webhook correlation supply failed_deliveries and total_deliveries in the snapshot.
Stripe's endpoint list does not include delivery counts. Amounts use Stripe minor units.
Exit codes are 0 for success, 1 for input or transport errors, 2 for FAIL with --fail-on-drift.""",
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--demo", action="store_true", help="Audit 1,000 synthetic subscriptions offline")
    source.add_argument("--stripe-snapshot", type=Path, metavar="JSON")
    source.add_argument("--stripe-key-env", metavar="ENV_NAME", help="Use a read-only rk_test_ or rk_live_ key")
    source.add_argument("--stripe-cli", action="store_true", help="Use the local authenticated Stripe CLI")
    parser.add_argument("--live", action="store_true",
                        help="With --stripe-cli, audit live mode (the Stripe CLI defaults to sandbox/test mode)")
    parser.add_argument("--app-state", type=Path, metavar="JSON_OR_CSV",
                        help="Include application entitlements to check access drift")
    parser.add_argument("--price-map", metavar="JSON_OR_FILE",
                        help='Inline JSON object or a JSON file, e.g. {"price_pro":"pro","plan_LegacyGold":"gold","price_basic":"free"}')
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
            id=f"sub_demo{i:04d}", customer=customer,
            status={0: "unpaid", 3: "past_due"}.get(i, "active"),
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


def _price_map(value):
    """Read --price-map from an inline JSON object or a file, without echoing either in errors."""
    try:
        if value.lstrip().startswith("{") and not os.path.isfile(value):
            data = json.loads(value)
        else:
            with open(value, encoding="utf-8-sig") as stream:
                data = json.load(stream)
    except OSError:
        raise InputError(
            "--price-map: neither a readable file nor an inline JSON object. "
            """Pass a file path or quoted JSON such as '{"price_basic":"free"}'.""",
            "--price-map: 読み取れるファイルでも JSON オブジェクトでもありません。"
            """ファイルのパス、または '{"price_basic":"free"}' のように引用符で囲んだ JSON を指定してください。""",
        ) from None
    except (ValueError, RecursionError):
        raise InputError(
            """--price-map: invalid JSON. Quote inline JSON in the shell, e.g. '{"price_basic":"free"}'.""",
            """--price-map: JSON の形式が不正です。直接指定する場合は '{"price_basic":"free"}' のように"""
            "シェルの引用符で囲んでください。",
        ) from None
    if not isinstance(data, dict):
        raise InputError("--price-map: expected a JSON object of price IDs and plan names.",
                         "--price-map: 価格 ID とプラン名を対応付ける JSON オブジェクトを指定してください。")
    mapping = {}
    for n, (price_id, plan) in enumerate(data.items(), 1):
        try:
            mapping[price_identifier(price_id)] = identifier(plan)
        except ValueError:
            raise InputError(f"--price-map entry {n}: invalid price ID or plan name.",
                             f"--price-map の{n}件目: 価格 ID またはプラン名が不正です。") from None
    return mapping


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
            try:
                fields = set(reader.fieldnames or ())
                if "status" not in fields or not fields.intersection(("customer", "customer_id", "stripe_customer_id")):
                    raise InputError(
                        "--app-state CSV row 1 (header): requires status and customer_id columns.",
                        "--app-state CSV の1行目（ヘッダー）: status と customer_id 列が必要です。",
                    )
                # line_num is the 1-indexed file row (header = row 1), as shown in spreadsheets.
                return [_entitlement(row, f"CSV row {reader.line_num}", f"CSV {reader.line_num}行目")
                        for row in reader]
            except csv.Error:
                raise InputError(f"--app-state CSV row {reader.line_num}: malformed CSV.",
                                 f"--app-state CSV の{reader.line_num}行目: CSV の形式が不正です。") from None
    data = _read(path)
    if isinstance(data, dict):
        data = data.get("entitlements", data.get("app_entitlements", data))
    return [_entitlement(row, f"entry {n}", f"{n}件目") for n, row in enumerate(_rows(data), 1)]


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


def _print_json(data):
    text = json.dumps(data, ensure_ascii=False, indent=2)
    try:
        text.encode(getattr(sys.stdout, "encoding", None) or "utf-8")
    except UnicodeEncodeError:
        # A legacy console encoding cannot show the text. Escapes keep the JSON valid.
        text = json.dumps(data, indent=2)
    print(text)


def _print_text(report, ja, warnings, mode):
    print("モード:" if ja else "Mode:", _MODES[mode][ja])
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
        # Quote a price ID with spaces, quotation marks or other punctuation so it still reads as one field.
        price_id = finding.price_id if re.fullmatch(r"[\w./:-]*", finding.price_id) else quoted(finding.price_id)
        print(f"[{finding.severity}] {finding.category}", *filter(None, (
            finding.customer_id, finding.subscription_id, price_id, finding.endpoint_id, finding.coupon_id,
        )))
        print(" ", finding.description_ja if ja else finding.description_en)
        print(" ", finding.action_ja if ja else finding.action_en)


def main(argv=None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.demo and (args.app_state or args.price_map is not None):
        parser.error("Incompatible demo input")
    if args.live and not args.stripe_cli:
        parser.error("--live requires --stripe-cli")
    start = perf_counter()
    warnings = []
    ja = args.locale == "ja"
    mode = "demo" if args.demo else "snapshot" if args.stripe_snapshot else None
    try:
        if args.demo:
            inputs = _demo()
        else:
            apps = _apps(args.app_state) if args.app_state is not None else None
            mapping = _price_map(args.price_map) if args.price_map is not None else {}
            if args.stripe_snapshot:
                inputs = _snapshot(args.stripe_snapshot)
            else:
                if args.stripe_cli:
                    client = StripeCLIClient(live=args.live)
                    mode = "live" if args.live else "sandbox"
                else:
                    client = StripeClient(os.environ.get(args.stripe_key_env, ""))
                    mode = "live" if client.mode == "live" else "test"
                warnings.extend(_JA_WARNINGS.get(w, w) if ja else w for w in client.warnings)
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
            inputs.update(app_entitlements=apps, price_to_plan=mapping,
                          subscriptions=list(subscription_records(inputs["subscriptions"])))
            _, conflicting = settle_subscriptions(inputs["subscriptions"])
            if conflicting:
                more = len(conflicting) - 20
                listed = ", ".join(conflicting[:20])
                warnings.append(
                    f"次の契約は記録が食い違っています: {listed}{f' ほか{more}件' if more > 0 else ''}。"
                    "これらの契約の監査結果は不完全な可能性があります。Stripe のデータを1回で出力し直してください。" if ja else
                    f"These subscriptions have conflicting records: {listed}{f' and {more} more' if more > 0 else ''}. "
                    "The result for them may be incomplete. Export the Stripe data again in one run."
                )
        report = reconcile_billing(**inputs)
    except StripeError as error:
        print(error, file=sys.stderr)
        return 1
    except InputError as error:
        print(error.ja if ja else error, file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, AttributeError, csv.Error, RecursionError):
        print("入力ファイルと請求項目を確認してください。" if ja else
              "Check input files and billing fields. See --help.", file=sys.stderr)
        return 1
    report = replace(report, elapsed_ms=round((perf_counter() - start) * 1000, 3))
    if args.format == "json":
        _print_json(dict(report.to_dict(), mode=mode, warnings=warnings))
    else:
        if hasattr(sys.stdout, "reconfigure"):
            # Never lose the report to a price ID the console encoding cannot show.
            sys.stdout.reconfigure(errors="backslashreplace")
        _print_text(report, ja, warnings, mode)
    return 2 if args.fail_on_drift and report.status == "FAIL" else 0


if __name__ == "__main__":
    raise SystemExit(main())

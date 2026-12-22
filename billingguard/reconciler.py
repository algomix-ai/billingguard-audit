"""Deterministic reconciliation of Stripe and application snapshots."""

from collections import defaultdict
from time import perf_counter

from .models import (
    REQUIRED_EVENTS, AppEntitlementRecord, AuditReport, DriftFinding,
    StripeCouponRecord, StripePriceRecord, StripeWebhookRecord, subscription_records,
)

UNPAID = "UNPAID_ACTIVE_DRIFT"
LOCKED = "PAID_INACTIVE_DRIFT"
PAST_DUE = "PAST_DUE_GRACE_PERIOD"
MISMATCH = "PLAN_OR_SEAT_MISMATCH"
WEBHOOK = "WEBHOOK_HEALTH_ISSUE"
PRICING = "PRICING_OR_COUPON_HAZARD"


def _records(rows, model):
    return [row if isinstance(row, model) else model.from_dict(row) for row in rows]


def _leak(terms, seats):
    """Round once, half up, in each currency's native minor unit."""
    if not seats:
        return {}
    if not terms or not terms.currency or terms.unit_amount is None:
        return dict(estimated_monthly_leak_cents=None)
    numerator, denominator = {
        "month": (1, 1), "year": (1, 12), "week": (433, 100), "day": (365, 12),
    }[terms.interval]
    denominator *= terms.interval_count
    amount = (terms.unit_amount * seats * numerator + denominator // 2) // denominator
    return dict(estimated_monthly_leak_cents=amount, currency=terms.currency.lower())


def _match(pool, app, price_to_plan):
    def rank(sub):
        plan = price_to_plan.get(sub.price_id, sub.plan_key)
        return (not (app.price_id and app.price_id == sub.price_id),
                not (plan and plan == app.plan_key), sub.subscription_id, sub.price_id)

    candidates = (sub for sub in pool if not app.subscription_id or sub.subscription_id == app.subscription_id)
    return min(candidates, key=rank, default=None)


def _covers(sub, app, price_to_plan):
    """Whether a past_due subscription is for the entitlement's own price and plan."""
    if app.price_id and sub.price_id != app.price_id:
        return False
    if app.plan_key:
        plan = price_to_plan.get(sub.price_id, sub.plan_key)
        if plan:
            return plan == app.plan_key
        # The map lists this plan's prices, so an unmapped price is something else.
        if sub.price_id and app.plan_key in price_to_plan.values():
            return False
    return True


def _access_findings(subscriptions, entitlements, price_to_plan, prices):
    # status=all also includes historical subscriptions. Match live ones first,
    # reserving explicit subscription/price links before customer-only matches.
    # past_due subscriptions are in Stripe's retry/dunning window: a grace period,
    # never revenue leakage and never a revocation prompt. The grace covers only
    # the entitlement's own plan and paid seats, not unrelated add-ons or extra seats.
    by_customer = defaultdict(list)
    apps = defaultdict(list)
    by_plan = defaultdict(list)
    for price_id, plan in price_to_plan.items():
        if price_id in prices and prices[price_id].active:
            by_plan[plan].append(price_id)
    for sub in subscriptions:
        by_customer[sub.customer_id].append(sub)
    for app in entitlements:
        if app.status in ("active", "trialing", "past_due") and app.is_paid and app.plan_key.lower() != "free":
            apps[app.customer_id].append(app)

    def order(sub):
        return sub.subscription_id, sub.price_id

    for customer in sorted(by_customer.keys() | apps.keys()):
        live, past_due, history = [], [], []
        for sub in by_customer[customer]:
            if sub.status in ("active", "trialing"):
                live.append(sub)
            elif sub.status == "past_due":
                past_due.append(sub)
            else:
                history.append(sub)
        live.sort(key=order)
        past_due.sort(key=order)
        for app in sorted(apps[customer], key=lambda a: (
            not a.subscription_id, not a.price_id, not a.plan_key, a.subscription_id,
            a.price_id, a.plan_key, a.seats is None, a.seats
        )):
            sub = _match(live, app, price_to_plan)
            if sub is not None:
                live.remove(sub)
            else:
                sub = _match([s for s in past_due if _covers(s, app, price_to_plan)], app, price_to_plan)
                if sub is not None:
                    past_due.remove(sub)
                    yield DriftFinding(
                        PAST_DUE, "MEDIUM",
                        "Subscription is past_due (payment retry / dunning in progress).",
                        "契約は past_due（決済の再試行・督促中）です。",
                        "Monitor Stripe payment retries and dunning status before revoking access.",
                        "即時停止せず、Stripe の自動再試行と督促状況を確認してください。",
                        customer_id=customer, subscription_id=sub.subscription_id,
                        price_id=sub.price_id, estimated_monthly_leak_cents=0,
                    )
            if sub is None:
                past = _match(history, app, price_to_plan)
                price_id = app.price_id or (past.price_id if past else "")
                # Only infer a price when the plan has one unambiguous active rate.
                candidates = by_plan.get(app.plan_key, ())
                if not price_id and len(candidates) == 1:
                    price_id = candidates[0]
                price = prices.get(price_id)
                if past and past.unit_amount is not None and past.currency and past.price_id == price_id:
                    price = past
                seats = app.seats if app.seats is not None else (past.quantity if past else 1)
                yield DriftFinding(
                    UNPAID, "CRITICAL",
                    "Paid access is enabled without a current subscription.",
                    "有効な契約がないのに有料権限が有効です。",
                    "Verify payment and revoke unearned access. Check cancellation handlers.",
                    "入金を確認し、未払いの権限を停止して解約処理を点検してください。",
                    customer_id=customer, subscription_id=past.subscription_id if past else app.subscription_id,
                    price_id=price_id, **_leak(price, seats),
                )
                continue

            plan = price_to_plan.get(sub.price_id, sub.plan_key)
            wrong_plan = ((app.price_id and sub.price_id and app.price_id != sub.price_id)
                          or (plan and app.plan_key and plan != app.plan_key))
            extra = app.seats - sub.quantity if app.seats is not None else 0
            if wrong_plan or extra:
                en, ja = [], []
                if wrong_plan:
                    en.append("The application plan differs from the Stripe price.")
                    ja.append("アプリのプランと Stripe 価格が一致しません。")
                if extra:
                    en.append(f"App seats {app.seats}, Stripe seats {sub.quantity}.")
                    ja.append(f"アプリは{app.seats}席、Stripe 契約は{sub.quantity}席です。")
                price = sub if sub.unit_amount is not None and sub.currency else prices.get(sub.price_id)
                yield DriftFinding(
                    MISMATCH, "HIGH" if wrong_plan or extra > 0 else "MEDIUM",
                    " ".join(en), "".join(ja),
                    "Check the price mapping and sync the plan and seats to Stripe's records.",
                    "価格対応表を確認し、契約に合わせてプランと席数を同期してください。",
                    customer_id=customer, subscription_id=sub.subscription_id, price_id=sub.price_id,
                    **_leak(price, max(0, extra)),
                )

        for sub in live:
            yield DriftFinding(
                LOCKED, "HIGH", "An active or trial subscription lacks paid access.",
                "有効または試用中の契約に有料権限がありません。",
                "Verify the customer link, restore access and replay the entitlement update.",
                "顧客の紐付けを確認し、権限を復旧して更新処理を再実行してください。",
                customer_id=customer, subscription_id=sub.subscription_id, price_id=sub.price_id,
            )


def _webhook_findings(webhooks, access_drift):
    for hook in sorted(webhooks, key=lambda h: h.endpoint_id):
        if hook.status == "disabled":
            yield DriftFinding(
                WEBHOOK, "CRITICAL", "Webhook endpoint is disabled.", "Webhook が無効です。",
                "Repair and re-enable the endpoint, then replay missed events.",
                "エンドポイントを修復して有効化し、未処理イベントを再送してください。",
                endpoint_id=hook.endpoint_id,
            )
        missing = [e for e in REQUIRED_EVENTS if e not in hook.enabled_events]
        if missing and "*" not in hook.enabled_events:
            events = ", ".join(missing)
            yield DriftFinding(
                WEBHOOK, "HIGH", f"Missing lifecycle events ({events}).",
                f"必須イベントの購読漏れがあります（{events}）。",
                "Subscribe to the missing events and test each handler.",
                "不足イベントを購読し、各ハンドラを検証してください。",
                endpoint_id=hook.endpoint_id,
            )
        total, failed = hook.total_deliveries, hook.failed_deliveries
        if total and total >= 5 and failed is not None and failed * 10 >= total:
            yield DriftFinding(
                WEBHOOK, "HIGH", f"Webhook delivery failures reached 10% or more ({failed}/{total}).",
                f"Webhook 配信失敗率が10%以上です（{failed}/{total}件）。",
                "Inspect delivery errors and retry failed events after repair.",
                "配信エラーを調査し、修復後に失敗イベントを再送してください。",
                endpoint_id=hook.endpoint_id,
            )
    # Endpoint configuration alone provides no delivery statistics.
    if access_drift and webhooks and all(h.failed_deliveries == 0 for h in webhooks):
        yield DriftFinding(
            WEBHOOK, "HIGH",
            "Possible silent webhook failure. Zero reported failures despite access drift "
            "suggest swallowed errors behind 200 OK or a missing handler.",
            "配信失敗0件でも権限ドリフトがあります。200 OK 握りつぶし／未実装ハンドラ疑い。",
            "Trace lifecycle events through persistence and acknowledge only after durable processing.",
            "イベントから権限保存まで追跡し、処理の永続化後にのみ成功を返してください。",
        )


def _pricing_findings(prices, coupons, free_price_ids):
    for price in sorted(prices, key=lambda p: p.price_id):
        if price.active and price.unit_amount == 0 and not price.is_free and price.price_id not in free_price_ids:
            yield DriftFinding(
                PRICING, "CRITICAL", "An active paid price is zero.", "有料想定の有効な価格が0です。",
                "Confirm free pricing is intentional or switch checkout to a verified price.",
                "無料設定の意図を確認し、誤設定なら決済に使う価格を切り替えてください。",
                price_id=price.price_id,
            )
    for coupon in sorted(coupons, key=lambda c: c.coupon_id):
        if coupon.valid and coupon.percent_off == 100 and coupon.max_redemptions is None:
            yield DriftFinding(
                PRICING, "HIGH", "A valid 100% coupon has unlimited redemptions.",
                "有効な100%割引クーポンに利用回数上限がありません。",
                "Review eligibility and replace the coupon with a capped offer.",
                "対象者を確認し、利用上限付きのクーポンに切り替えてください。",
                coupon_id=coupon.coupon_id,
            )


def reconcile_billing(subscriptions, app_entitlements=None, webhooks=(), prices=(), coupons=(),
                      *, price_to_plan=None, free_price_ids=()) -> AuditReport:
    """Pass None for Stripe-only checks. An empty entitlement list still checks access."""
    start = perf_counter()
    subscriptions = list(subscription_records(subscriptions))
    hooks = _records(webhooks, StripeWebhookRecord)
    prices = _records(prices, StripePriceRecord)
    coupons = _records(coupons, StripeCouponRecord)
    mapping = price_to_plan or {}
    apps = []
    findings = []
    if app_entitlements is not None:
        apps = _records(app_entitlements, AppEntitlementRecord)
        findings.extend(_access_findings(subscriptions, apps, mapping, {p.price_id: p for p in prices}))
    drift = any(f.category in (UNPAID, LOCKED) for f in findings)
    findings.extend(_webhook_findings(hooks, drift))
    free = set(free_price_ids) | {key for key, value in mapping.items() if value == "free"}
    findings.extend(_pricing_findings(prices, coupons, free))

    counts = dict.fromkeys((UNPAID, LOCKED, PAST_DUE, MISMATCH, WEBHOOK, PRICING), 0)
    leaks = defaultdict(int)
    status = "WARN" if findings else "PASS"
    for finding in findings:
        counts[finding.category] += 1
        if finding.severity in ("HIGH", "CRITICAL"):
            status = "FAIL"
        if finding.estimated_monthly_leak_cents:
            leaks[finding.currency] += finding.estimated_monthly_leak_cents
    n = len({s.subscription_id for s in subscriptions})
    return AuditReport(
        status, n, len(apps), counts, dict(sorted(leaks.items())),
        f"{status} — {n} subscriptions, {len(apps)} entitlements, {len(findings)} findings.",
        f"{status} — 契約{n}件、アプリ権限{len(apps)}件、検出{len(findings)}件。",
        findings, round((perf_counter() - start) * 1000, 3),
    )

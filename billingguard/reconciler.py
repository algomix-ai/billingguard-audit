"""Deterministic reconciliation of Stripe and application snapshots."""

import json
from collections import defaultdict, deque
from dataclasses import replace
from heapq import heappop, heappush
from itertools import islice
from operator import mul
from time import perf_counter

from .models import (
    REQUIRED_EVENTS, AppEntitlementRecord, AuditReport, DriftFinding,
    StripeCouponRecord, StripePriceRecord, StripeWebhookRecord, settle_subscriptions,
    subscription_records,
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


def _catalog(prices):
    """One record per price ID. Conflicting duplicates keep the ID but lose the amount."""
    grouped = defaultdict(list)
    for price in prices:
        grouped[price.price_id].append(price)
    catalog = {}
    for price_id, rows in grouped.items():
        # A row without an amount adds nothing, so it cannot contradict one that has it.
        rates = {_rate(row): row for row in rows if row.unit_amount is not None}
        price = next(iter(rates.values())) if rates else rows[0]
        catalog[price_id] = replace(price, active=any(row.active for row in rows),
                                    unit_amount=price.unit_amount if len(rates) == 1 else None)
    return catalog


def _rate(terms):
    """Sortable amount, or an empty tuple when it is unknown."""
    if terms is None or terms.unit_amount is None:
        return ()
    return terms.currency.lower(), terms.unit_amount, terms.interval, terms.interval_count


def quoted(price_id):
    """Quote and escape an ID, so quotation marks inside it cannot look like its end."""
    return json.dumps(price_id, ensure_ascii=False)


def _group(sub):
    if sub.status in ("active", "trialing"):
        return "live"
    return "past_due" if sub.status == "past_due" else "past"


# Customers with more eligible row and subscription pairs than this are approximated.
# 100 rows with 100 subscription items, ended ones included, never do.
EXACT_PAIRS = 10_000


def _flow(size, arcs):
    """Units per (start, end, capacity, cost) arc that bring all supply from node 0 to node 1 at least cost.

    Primal-dual method: shortest paths give node prices, then arcs that cost nothing
    at those prices are filled. Costs must not be negative.
    """
    graph = [[] for _ in range(size)]
    ends, room, costs = [], [], []
    for start, end, capacity, cost in arcs:
        graph[start].append(len(ends))
        graph[end].append(len(ends) + 1)
        ends += end, start
        room += capacity, 0
        costs += cost, -cost
    prices = [0] * size
    while True:
        distance, done, heap = [None] * size, [False] * size, [(0, 0)]
        distance[0] = 0
        while heap and not done[1]:
            so_far, node = heappop(heap)
            if done[node]:
                continue
            done[node] = True
            base = so_far + prices[node]
            for arc in graph[node]:
                end = ends[arc]
                if room[arc] and not done[end]:
                    total = base + costs[arc] - prices[end]
                    if distance[end] is None or total < distance[end]:
                        distance[end] = total
                        heappush(heap, (total, end))
        if not done[1]:
            return room[1::2]
        for node in range(size):
            prices[node] += distance[node] if done[node] else distance[1]
        filled = True
        while filled:
            filled = False
            seen, tried, path, node = [False] * size, [0] * size, [], 0
            while True:
                seen[node] = True
                arcs = graph[node]
                while tried[node] < len(arcs):
                    arc = arcs[tried[node]]
                    end = ends[arc]
                    if room[arc] and not seen[end] and prices[node] + costs[arc] == prices[end]:
                        break
                    tried[node] += 1
                else:
                    if not path:
                        break
                    node = ends[path.pop() ^ 1]
                    tried[node] += 1
                    continue
                path.append(arc)
                node = end
                if node == 1:
                    units = min(room[arc] for arc in path)
                    for arc in path:
                        room[arc] -= units
                        room[arc ^ 1] += units
                        seen[ends[arc]] = False
                    filled, path, node = True, [], 0


def _match(rows, columns, ways, index):
    """Pair members of rows with members of columns at least total cost. Returns {member: member}.

    ways has the (target, cost) options of each row. A target is a column, a key of
    index for any column listed there, or None for no partner.
    """
    first = 2 + len(rows)  # nodes: source, sink, rows, columns, keys
    last = first + len(columns)
    keys = {key: last + n for n, key in enumerate(index)}
    arcs = [(first + n, 1, len(members), 0) for n, members in enumerate(columns)]
    for key, node in keys.items():
        arcs += [(node, first + column, len(columns[column]), 0) for column in index[key]]
    for node, (members, options) in enumerate(zip(rows, ways), 2):
        arcs.append((0, node, len(members), 0))
        low = min(cost for _, cost in options)
        for target, cost in options:
            end = 1 if target is None else keys[target] if keys else first + target
            arcs.append((node, end, len(members), cost - low))

    used = defaultdict(deque)
    for (start, end, *_), units in zip(arcs, _flow(last + len(keys), arcs)):
        if units:
            used[start].append([end, units])
    taken = [iter(members) for members in columns]
    pairs = {}
    for start, members in enumerate(rows, 2):
        for member in members:
            node = start
            while node != 1 and not first <= node < last:
                way = used[node][0]
                way[1] -= 1
                if not way[1]:
                    used[node].popleft()
                node = way[0]
            if node != 1:
                pairs[member] = next(taken[node - first])
    return pairs


def _pack(vectors, units):
    """One integer per vector. Sums of up to that many integers compare like the summed vectors."""
    weights, weight = [], 1
    for column in reversed(list(zip(*vectors))):
        weights.append(weight)
        weight *= 2 * units * max(map(abs, column)) + 1
    weights.reverse()
    return [sum(map(mul, vector, weights)) for vector in vectors]


def _claims(app, plan, known):
    """(exact price, same plan or link, key) for what a row may be matched to, strongest first.

    A key is (group, scope, price_id, plan). Scope is a subscription ID or "" for any,
    and None means any price or any plan. A plan of "" is unknown. known says whether
    any price or subscription is known to belong to the row's plan.
    """
    scope, price = app.subscription_id, app.price_id
    for group in ("live", "past_due", "past"):
        if price and (scope or plan):
            yield 1, 1, (group, scope, price, None if scope else plan)
        if price and not scope:
            # The same price mapped to another plan earns no dunning grace.
            yield 1, 0, (group, "", price, "" if plan and group == "past_due" else None)
        if scope or plan:
            yield 0, 1, (group, scope, None, None if scope else plan)
        if scope:
            continue
        if group == "live" or not (price or plan):
            yield 0, 0, (group, "", None, None)
        elif not price:
            # Dunning grace and history need a plausible link: not another plan, and
            # not an unmapped price when this plan's prices are known.
            yield 0, 0, (group, "", "" if known else None, "")


class _Customer:
    """One customer's paid app rows and subscriptions."""

    def __init__(self, apps, subs, catalog):
        self.catalog, plan_of = catalog, catalog.plan_of
        # Both orders are total, so results never depend on the order of the input.
        self.apps = apps = sorted(apps, key=self.row_kind, reverse=True)
        linked = {app.subscription_id for app in apps}
        self.subs = subs = sorted(subs, key=lambda sub: (self.sub_kind(sub, linked), sub.subscription_id))
        own_plans = {plan_of(sub) for sub in subs}
        self.plans = [app.plan_key or catalog.mapping.get(app.price_id, "") for app in apps]
        self.known = [bool(plan) and (plan in catalog.mapped_plans or plan in own_plans) for plan in self.plans]
        self.ended_plans = {plan_of(sub) for sub in subs if _group(sub) == "past"}
        # Products held by subscriptions that are not live, as (price or plan, plan).
        self.earlier = {(s.price_id or plan_of(s), plan_of(s)) for s in subs if _group(s) != "live"} - {("", "")}

    @staticmethod
    def row_kind(app):
        return app.subscription_id, app.price_id, app.plan_key, app.seats is not None, app.seats or 0

    def sub_kind(self, sub, linked):
        """Group and key fields first, then the rest of what a finding can depend on."""
        return (_group(sub), sub.subscription_id if sub.subscription_id in linked else "", sub.price_id,
                self.catalog.plan_of(sub), -sub.quantity, _rate(sub), sub.currency)

    def conflicts(self, sub):
        """Whether the customer also held something at another price and not known as the same plan."""
        plan = self.catalog.plan_of(sub)
        label = sub.price_id or plan
        return any(other != label and not (plan and other_plan == plan) for other, other_plan in self.earlier)

    def findings(self):
        """All findings, and (kind, subscription) for doubts that are reported once for all customers."""
        apps, subs = self.apps, self.subs
        current = [n for n, sub in enumerate(subs) if _group(sub) != "past"]
        if not apps or not subs:
            pairs = {}
        elif len(apps) == len(current) == 1 and _group(subs[current[0]]) == "live" and (
                apps[0].subscription_id in ("", subs[current[0]].subscription_id)):
            pairs = {0: current[0]}  # the normal case has nothing to choose
        else:
            pairs = self.allocate()
        findings, doubts = [], []
        for n in range(len(apps)):
            found, doubt = self.judge(n, subs[pairs[n]] if n in pairs else None)
            findings += found
            if doubt:
                doubts.append((doubt, subs[pairs[n]]))
        used = set(pairs.values())
        for n, sub in enumerate(subs):
            if n not in used and _group(sub) == "live":
                findings.append(DriftFinding(
                    LOCKED, "HIGH", "An active or trial subscription lacks paid access.",
                    "有効または試用中の契約に有料権限がありません。",
                    "Verify the customer link, restore access and replay the entitlement update.",
                    "顧客の紐付けを確認し、権限を復旧して更新処理を再実行してください。",
                    customer_id=sub.customer_id, subscription_id=sub.subscription_id, price_id=sub.price_id,
                ))
        return findings, doubts

    def allocate(self):
        """Match rows to subscriptions one to one. Returns {row position: subscription position}.

        The whole rule is the order of the columns in cost(). Rows and subscriptions
        that differ in nothing but their ID are handled as one kind with a count.
        """
        linked = {app.subscription_id for app in self.apps}
        rows, kinds = defaultdict(list), defaultdict(list)
        for n, app in enumerate(self.apps):
            rows[self.row_kind(app)].append(n)
        for n, sub in enumerate(self.subs):
            kinds[self.sub_kind(sub, linked)].append(n)
        rows, columns = list(rows.values()), list(kinds.values())
        index = defaultdict(list)
        for column, (group, scope, price, plan, *_) in enumerate(kinds):
            for key in {(group, s, p, q) for s in ("", scope) for p in (None, price) for q in (None, plan)}:
                index[key].append(column)

        claims = []
        for members in rows:
            n = members[0]
            claims.append([claim for claim in _claims(self.apps[n], self.plans[n], self.known[n])
                           if claim[2] in index and self.usable(claim, index, columns)])
        options, total = [], 0  # per kind of row: {kind of subscription: evidence}
        for claimed in claims:
            best = {}
            for exact, related, key in claimed:
                for column in index[key]:
                    best.setdefault(column, (key[0], exact, related))
            options.append(best)
            total += len(best)
            if total > EXACT_PAIRS:
                # Too many to compare each pair: match on evidence alone, through one node per key.
                options = [{key: (key[0], exact, related) for exact, related, key in claimed} for claimed in claims]
                break
        exact = total <= EXACT_PAIRS

        targets, vectors = [], []
        for members, best in zip(rows, options):
            for target, evidence in (*best.items(), (None, ("past", 0, 0))):
                sub = self.subs[columns[target][0]] if exact and target is not None else None
                targets.append(target)
                vectors.append(self.cost(evidence, target is not None, self.judge(members[0], sub) if exact else None))
        currencies = sorted({currency for _, leak in vectors for currency in leak})
        costs = _pack([(*vector, *(leak.get(currency, 0) for currency in currencies)) for vector, leak in vectors],
                      len(self.apps))
        if exact and len(self.apps) == 1:
            target = targets[costs.index(min(costs))]
            return {} if target is None else {0: columns[target][0]}
        ways = iter(zip(targets, costs))
        return _match(rows, columns, [list(islice(ways, len(best) + 1)) for best in options], {} if exact else index)

    def usable(self, claim, index, columns):
        """Without evidence, several past prices would make the amount of an unpaid row a guess."""
        exact, related, key = claim
        return exact or related or key[0] != "past" or len({
            sub.price_id or _rate(sub) for sub in (self.subs[columns[n][0]] for n in index[key])}) == 1

    def cost(self, evidence, matched, judged):
        """What one row adds to the customer's result, most important first, and its leak by currency.

        The columns after the findings only settle ties, so that neither the counts
        nor the amounts in the report depend on how IDs sort.
        """
        group, exact, related = evidence
        current, live = group != "past", group == "live"
        high = other = known = unknown = shared = 0
        leak = {}
        if judged is not None:
            findings, doubt = judged
            shared = doubt == "HIGH"
            high = sum(f.severity == "HIGH" for f in findings) + shared
            other = sum(f.severity == "MEDIUM" for f in findings) + (doubt is not None and not shared)
            for finding in findings:
                if finding.estimated_monthly_leak_cents:
                    known += finding.estimated_monthly_leak_cents
                    leak[finding.currency] = finding.estimated_monthly_leak_cents
                unknown += finding.estimated_monthly_leak_cents is None
            # Every live subscription that gets a row is one HIGH finding less.
            high -= live
        else:
            # Seats were not compared, so a live subscription may look usable when it is not.
            # Report too many without access rather than too few.
            high += live
        if current:
            return (-exact, -related, 0, high, unknown, known, other, -live, -shared, 0, 0, 0, 0, 0), leak
        return (0, 0, 1, 0, 0, 0, 0, 0, 0, -exact, -related, -matched, unknown, known), leak

    def judge(self, n, sub):
        """Findings for one row on one subscription, and the doubt it shares with other customers, if any."""
        if sub is None or _group(sub) == "past":
            return [self.unpaid(n, sub)], None
        app, app_plan, plan = self.apps[n], self.plans[n], self.catalog.plan_of(sub)
        findings, doubt = [], None
        if sub.status == "past_due":
            findings.append(DriftFinding(
                PAST_DUE, "MEDIUM",
                "Subscription is past_due (payment retry / dunning in progress).",
                "契約は past_due（決済の再試行・督促中）です。",
                "Monitor Stripe payment retries and dunning status before revoking access.",
                "即時停止せず、Stripe の自動再試行と督促状況を確認してください。",
                customer_id=app.customer_id, subscription_id=sub.subscription_id,
                price_id=sub.price_id, estimated_monthly_leak_cents=0,
            ))

        wrong_plan = plan and app_plan and plan != app_plan
        wrong_price = app.price_id and sub.price_id and app.price_id != sub.price_id
        extra = app.seats - sub.quantity if app.seats is not None else 0
        seats_en = f"App seats {app.seats}, Stripe seats {sub.quantity}." if extra else ""
        seats_ja = f"アプリは{app.seats}席、Stripe 契約は{sub.quantity}席です。" if extra else ""
        leak = _leak(self.catalog.terms_of(sub), max(0, extra))

        # A live subscription matched without a link, price or plan in common.
        if sub.status != "past_due" and not app.subscription_id:
            if not (app_plan or app.price_id):
                if self.conflicts(sub):
                    doubt = "UNSPECIFIED"
            elif not plan and app.price_id != (sub.price_id or None):
                conflict = self.conflicts(sub)
                if (app.price_id or self.known[n]) and (sub.price_id or conflict):
                    if app.price_id or extra or app_plan in self.ended_plans:
                        return [replace(_unidentified_finding(
                            "HIGH", [(app.customer_id, sub)], seats_en and " " + seats_en, seats_ja), **leak)], None
                    return findings, "HIGH"
                if conflict:
                    doubt = "MEDIUM"

        if wrong_plan or wrong_price or extra:
            en, ja = [], []
            if wrong_plan:
                en.append("The application plan differs from the Stripe price.")
                ja.append("アプリのプランと Stripe 価格が一致しません。")
            elif wrong_price:
                en.append("The application price_id differs from the current Stripe price.")
                ja.append("アプリの price_id と現在の Stripe 価格が一致しません。")
            if extra:
                en.append(seats_en)
                ja.append(seats_ja)
            findings.append(DriftFinding(
                MISMATCH, "HIGH" if wrong_plan or wrong_price or extra > 0 else "MEDIUM",
                " ".join(en), "".join(ja),
                "Check the price mapping and sync the plan and seats to Stripe's records.",
                "価格対応表を確認し、契約に合わせてプランと席数を同期してください。",
                customer_id=app.customer_id, subscription_id=sub.subscription_id, price_id=sub.price_id,
                **leak,
            ))
        return findings, doubt

    def unpaid(self, n, past):
        """The finding for a row without a current subscription. past is an ended one that describes it."""
        app, app_plan, catalog = self.apps[n], self.plans[n], self.catalog
        subscription_id = past.subscription_id if past else app.subscription_id
        # A linked subscription for another plan says nothing about this plan's price.
        if past and app_plan and catalog.plan_of(past) not in ("", app_plan) and past.price_id != app.price_id:
            past = None
        price_id = app.price_id or (past.price_id if past else "")
        # Only infer a price when the plan has one unambiguous active rate.
        candidates = catalog.by_plan.get(app.plan_key, ())
        if not price_id and len(candidates) == 1:
            price_id = candidates[0]
        price = catalog.prices.get(price_id)
        if past and past.unit_amount is not None and past.currency and past.price_id == price_id:
            price = past
        seats = app.seats if app.seats is not None else (past.quantity if past else 1)
        return DriftFinding(
            UNPAID, "CRITICAL",
            "Paid access is enabled without a current subscription.",
            "有効な契約がないのに有料権限が有効です。",
            "Verify payment and revoke unearned access. Check cancellation handlers.",
            "入金を確認し、未払いの権限を停止して解約処理を点検してください。",
            customer_id=app.customer_id, subscription_id=subscription_id,
            price_id=price_id, **_leak(price, seats),
        )


class _Catalog:
    """What the price map and the price list say about plans and amounts."""

    def __init__(self, price_to_plan, prices):
        self.mapping, self.prices = price_to_plan, prices
        self.mapped_plans = set(price_to_plan.values())
        self.by_plan = defaultdict(list)
        for price_id, plan in price_to_plan.items():
            if price_id in prices and prices[price_id].active:
                self.by_plan[plan].append(price_id)

    def plan_of(self, sub):
        return self.mapping.get(sub.price_id) or sub.plan_key

    def terms_of(self, sub):
        return sub if sub.unit_amount is not None and sub.currency else self.prices.get(sub.price_id)


def _unidentified_finding(severity, affected, extra_en="", extra_ja="", *, unspecified=False):
    """One finding for (customer, subscription) pairs that share a cause. The first pair is shown.

    unspecified means that the app rows name neither a plan nor a price.
    """
    customer, sub = affected[0]
    prices = list(dict.fromkeys(s.price_id for _, s in affected if s.price_id))
    price_en = "price " + ", ".join(map(quoted, prices[:20])) if prices else "no price ID"
    price_ja = "価格 " + "、".join(map(quoted, prices[:20])) + " " if prices else "価格 ID のない契約"
    if len(prices) > 20:
        price_en += f" and {len(prices) - 20} more"
        price_ja += f"ほか{len(prices) - 20}件"
    count = len({c for c, _ in affected})
    many_en = f" Affects {count} customers; the first is shown." if count > 1 else ""
    many_ja = f"対象は{count}顧客で、先頭の1件を表示しています。" if count > 1 else ""
    if severity == "HIGH":
        en = (f"Paid access cannot be tied to a subscription for that plan. The current subscription uses "
              f"{price_en}, which is not mapped to a plan: it may be a legacy price of the same plan "
              "or a different product.")
        ja = (f"有料権限を、そのプランの契約に紐付けられません。現在の契約は{price_ja}で、プランとの対応が"
              "不明です。同じプランの旧価格か、別の商品の可能性があります。")
    elif unspecified:
        en = (f"Paid access could not be verified. The app state names no plan or price, the current "
              f"subscription uses {price_en}, and the customer also has a past or overdue subscription "
              "at another price.")
        ja = (f"有料権限を確認できません。アプリ状態にプランも価格もなく、現在の契約は{price_ja}ですが、"
              "別価格の過去または支払い遅延の契約もあります。")
    else:
        en = (f"Paid access could not be verified. The current subscription uses {price_en}, the customer also "
              "has a past or overdue subscription at another price, and no price-to-plan evidence "
              "shows which one grants access.")
        ja = (f"有料権限を確認できません。現在の契約は{price_ja}ですが、別価格の過去または支払い遅延の契約もあり、"
              "どちらが権限の根拠かを示す価格とプランの対応がありません。")
    if unspecified:
        action_en = ("Export plan_key or price_id for each customer in the app state. "
                     "plan_key also needs --price-map to be checked.")
        action_ja = ("アプリ状態に顧客ごとの plan_key または price_id を出力してください。"
                     "plan_key の照合には --price-map も必要です。")
    else:
        action_en = ("Supply --price-map with this price, or price_id in the app state. "
                     "If it is a different product, verify payment before changing access.")
        action_ja = ("この価格を --price-map に追加するか、アプリ状態に price_id を指定してください。"
                     "別の商品であれば、権限を変更する前に入金を確認してください。")
    return DriftFinding(
        MISMATCH, severity, en + many_en + extra_en, ja + many_ja + extra_ja, action_en, action_ja,
        customer_id=customer, subscription_id=sub.subscription_id, price_id=sub.price_id,
    )


def _access_findings(subscriptions, entitlements, price_to_plan, prices):
    # past_due subscriptions are in Stripe's retry/dunning window: a grace period,
    # never revenue leakage and never a revocation prompt. The grace covers only
    # the entitlement's own plan and paid seats, not unrelated add-ons or extra seats.
    catalog = _Catalog(price_to_plan, prices)
    apps_by_customer = defaultdict(list)
    by_customer = defaultdict(list)
    for sub in subscriptions:
        by_customer[sub.customer_id].append(sub)
    for app in entitlements:
        if app.status in ("active", "trialing", "past_due") and app.is_paid and app.plan_key.lower() != "free":
            apps_by_customer[app.customer_id].append(app)

    # Without customer-specific evidence the cause is a missing mapping or export
    # column, not the customer. Report each kind once and name the prices.
    shared = defaultdict(list)
    for customer in sorted(by_customer.keys() | apps_by_customer.keys()):
        findings, doubts = _Customer(
            apps_by_customer.get(customer, []), by_customer.get(customer, []), catalog).findings()
        yield from findings
        for kind, sub in doubts:
            shared[kind].append((customer, sub))

    for kind, affected in sorted(shared.items()):
        yield _unidentified_finding("HIGH" if kind == "HIGH" else "MEDIUM", affected,
                                    unspecified=kind == "UNSPECIFIED")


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
    """Pass None for Stripe-only checks. An empty entitlement list still checks access.

    Conflicting records of a subscription are never a PASS, and the summary counts them.
    """
    start = perf_counter()
    subscriptions, conflicting = settle_subscriptions(subscription_records(subscriptions))
    hooks = _records(webhooks, StripeWebhookRecord)
    prices = _records(prices, StripePriceRecord)
    coupons = _records(coupons, StripeCouponRecord)
    mapping = price_to_plan or {}
    apps = []
    findings = []
    if app_entitlements is not None:
        apps = _records(app_entitlements, AppEntitlementRecord)
        findings.extend(_access_findings(subscriptions, apps, mapping, _catalog(prices)))
    drift = any(f.category in (UNPAID, LOCKED) for f in findings)
    findings.extend(_webhook_findings(hooks, drift))
    free = set(free_price_ids) | {key for key, value in mapping.items() if value == "free"}
    findings.extend(_pricing_findings(prices, coupons, free))

    counts = dict.fromkeys((UNPAID, LOCKED, PAST_DUE, MISMATCH, WEBHOOK, PRICING), 0)
    leaks = defaultdict(int)
    status = "WARN" if findings or conflicting else "PASS"
    for finding in findings:
        counts[finding.category] += 1
        if finding.severity in ("HIGH", "CRITICAL"):
            status = "FAIL"
        if finding.estimated_monthly_leak_cents:
            leaks[finding.currency] += finding.estimated_monthly_leak_cents
    n = len({s.subscription_id for s in subscriptions})
    return AuditReport(
        status, n, len(apps), counts, dict(sorted(leaks.items())),
        f"{status} — {n} subscriptions, {len(apps)} entitlements, {len(findings)} findings."
        + (f" {len(conflicting)} subscriptions have conflicting records." if conflicting else ""),
        f"{status} — 契約{n}件、アプリ権限{len(apps)}件、検出{len(findings)}件。"
        + (f"記録が食い違う契約{len(conflicting)}件。" if conflicting else ""),
        findings, round((perf_counter() - start) * 1000, 3),
    )

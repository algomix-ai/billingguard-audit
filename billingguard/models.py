"""Allowlisted billing inputs. Amounts are always Stripe minor units (JPY = yen)."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, replace
from typing import Any

REQUIRED_EVENTS = (
    "customer.subscription.deleted",
    "invoice.payment_failed",
    "customer.subscription.updated",
)

# Drop unknown keys at JSON decode time, including inside expanded Stripe objects.
_JSON_KEYS = frozenset("""
    subscriptions entitlements app_entitlements webhooks webhook_endpoints prices coupons data has_more
    id customer customer_id stripe_customer_id subscription_id status plan_key plan
    price_id price items quantity seats unit_amount unit_amount_cents amount currency
    recurring interval interval_count is_paid is_free allow_free
    endpoint_id enabled_events total_deliveries deliveries failed_deliveries failures
    active coupon_id valid percent_off max_redemptions
""".split())


def billing_fields(row: dict) -> dict:
    return {k: v for k, v in row.items() if k in _JSON_KEYS}


def _object_id(value):
    return value.get("id") if isinstance(value, dict) else value


def identifier(value, prefix: str = "") -> str:
    # API keys and webhook signing secrets are never IDs, and must not reach a report.
    if not isinstance(value, str) or re.search(r"(?:sk|rk)_(?:test|live)_|whsec_", value):
        raise ValueError("Invalid billing identifier")
    if prefix:
        if not re.fullmatch(re.escape(prefix) + r"[a-zA-Z0-9_.-]+", value):
            raise ValueError("Invalid billing identifier")
    elif len(value) > 255 or not value.isprintable() or not value.strip():
        raise ValueError("Invalid billing identifier")
    return value


def price_identifier(value) -> str:
    """Stripe price IDs, legacy plan_... and custom plan IDs (e.g. gold/2024, ゴールド月額).

    Any printable text up to 255 characters, except API keys, webhook signing secrets and email-like values.
    """
    # The ideographic space is ordinary Japanese text, but str.isprintable() rejects it.
    identifier(value.replace("\u3000", " ") if isinstance(value, str) else value)
    if re.search("[@\uff20]", value):
        raise ValueError("Invalid billing identifier")
    return value


def _number(value, default=None):
    if value is None or value == "":
        return default
    if isinstance(value, str) and re.fullmatch("[0-9]+", value):
        value = int(value)
    return value


def _check_count(value):
    if type(value) is not int or value < 0:
        raise ValueError("Expected a non-negative integer")


def _flag(value) -> bool:
    if value in (True, "true", "1"):
        return True
    if value in (False, "false", "0"):
        return False
    raise ValueError("Expected a boolean")


def _customer(row):
    return _object_id(row.get("customer_id") or row.get("stripe_customer_id") or row.get("customer"))


def _field(name, check, *args):
    """Name the failing field without ever echoing its value."""
    try:
        return check(*args)
    except (TypeError, ValueError):
        raise ValueError(f"Invalid {name}") from None


def _check_access(record, choices):
    _field("customer_id", identifier, record.customer_id, "cus_")
    if record.subscription_id != "":
        _field("subscription_id", identifier, record.subscription_id, "sub_")
    if record.price_id != "":
        _field("price_id", price_identifier, record.price_id)
    if record.plan_key != "":
        _field("plan_key", identifier, record.plan_key)
    if record.status not in choices:
        raise ValueError("Invalid status")


def _check_terms(record):
    if record.unit_amount is not None:
        _check_count(record.unit_amount)
    _check_count(record.interval_count)
    if record.interval not in ("year", "month", "week", "day") or not record.interval_count:
        raise ValueError("Invalid recurrence")
    if record.currency != "" and not re.fullmatch("[a-zA-Z]{3}", record.currency):
        raise ValueError("Invalid currency")


def _terms(row):
    recurring = row.get("recurring") or {}
    interval = recurring.get("interval") or row.get("interval") or "month"
    count = _number(recurring.get("interval_count", row.get("interval_count")), 1)
    currency = row.get("currency") or ""
    return dict(
        unit_amount=_number(row.get("unit_amount", row.get("unit_amount_cents", row.get("amount")))),
        currency=currency.lower(), interval=interval, interval_count=count,
    )


@dataclass(frozen=True, slots=True)
class StripeSubscriptionRecord:
    subscription_id: str
    customer_id: str
    status: str
    price_id: str = ""
    quantity: int = 1
    unit_amount: int | None = None
    currency: str = ""
    interval: str = "month"
    interval_count: int = 1
    plan_key: str = ""
    # Stripe's si_... ID when the input has one, else the position ("#1") in an item list, else "".
    item_id: str = ""
    # Item IDs and contents of the complete item list this record came from. Empty for a flat row.
    item_list: tuple = ()

    def __post_init__(self):
        if not self.subscription_id:
            raise ValueError("Missing subscription ID")
        _check_access(self, ("active", "trialing", "past_due", "canceled", "unpaid",
                             "incomplete", "incomplete_expired", "paused"))
        if self.item_id != "":
            _field("item_id", identifier, self.item_id)
        _check_terms(self)
        _check_count(self.quantity)

    @classmethod
    def from_dict(cls, row, item=None):
        if item is None:
            items = (row.get("items") or {}).get("data", [])
            if len(items) > 1:
                raise ValueError("Use subscription_records for multi-item subscriptions")
            item = items[0] if items else row
        price = item.get("price") or row.get("price_id")
        details = price if isinstance(price, dict) else row
        return cls(
            subscription_id=row.get("subscription_id") or row.get("id"),
            customer_id=_customer(row), status=row.get("status"),
            price_id=_object_id(price) if price else "",
            quantity=_number(item.get("quantity", row.get("seats")), 1),
            plan_key=row.get("plan_key") or "",
            item_id=_item_id(item),
            **_terms(details),
        )


def _item_id(item):
    # In a flat row, id is normally the subscription.
    value = item.get("id")
    return value if isinstance(value, str) and value.startswith("si_") else ""


def subscription_records(rows):
    """One record per subscription item. Exact repeats, as in overlapping exports, are dropped.

    Records that disagree are all kept. settle_subscriptions resolves them.
    """
    seen = set()
    for row in rows:
        if isinstance(row, StripeSubscriptionRecord):
            records = [row]
        else:
            items = row.get("items") or {}
            if items.get("has_more"):
                raise ValueError("Incomplete subscription item list")
            records = [StripeSubscriptionRecord.from_dict(row, item) for item in items.get("data") or [row]]
            if items.get("data"):
                records.sort(key=lambda record: (_content(record), record.item_id))
                # Equal items without an ID are separate items. The position keeps them apart.
                records = list(dict.fromkeys(replace(record, item_id=record.item_id or f"#{n}")
                                             for n, record in enumerate(records, 1)))
                item_list = tuple((record.item_id, _content(record)) for record in records)
                records = [replace(record, item_list=item_list) for record in records]
        for record in records:
            if record not in seen:
                seen.add(record)
                yield record


def _content(record):
    """What a record says about its item. Less access sorts first."""
    return (
        {"active": 2, "trialing": 2, "past_due": 1}.get(record.status, 0), record.quantity, record.status,
        record.customer_id, record.price_id, record.plan_key, record.unit_amount is not None,
        record.unit_amount or 0, record.currency, record.interval, record.interval_count,
    )


def _product(record):
    return record.customer_id, record.price_id, record.plan_key


def _copies(rows):
    """The copies of one subscription, each as {item: {content: record}}.

    Every item list is a copy. All flat rows together are one more.
    """
    lists, flat, item_ids = defaultdict(lambda: defaultdict(dict)), defaultdict(dict), {}
    for record in rows:
        if record.item_list:
            lists[record.item_list][record.item_id][_content(record)] = record
        elif record.item_id:
            item_ids[_content(record)] = item_ids[record.price_id] = record.item_id
    loose = [record for record in rows if not record.item_list]
    # Without an ID and a price, nothing shows which item a row repeats.
    vague = not all(record.item_id for record in loose) and not all(record.price_id for record in loose)
    for record in loose:
        # An export without item IDs describes the same items as one with them.
        item = record.item_id or item_ids.get(_content(record)) or item_ids.get(record.price_id)
        flat["#" if vague else item or "#" + record.price_id][_content(record)] = record
    return [*lists.values(), *([flat] if flat else [])]


def _agree(rows, copies):
    contents = {tuple(sorted(content for versions in copy.values() for content in versions)) for copy in copies}
    # Item IDs can only be compared between copies that have them.
    named = {frozenset((item, *versions) for item, versions in copy.items())
             for copy in copies if not any(item.startswith("#") for item in copy)}
    return (len(contents) == 1 and len(named) < 2 and len({(row.status, row.customer_id) for row in rows}) == 1
            and all(len(versions) == 1 for copy in copies for versions in copy.values()))


def settle_subscriptions(records):
    """One record per subscription item, and the sorted IDs of subscriptions whose records disagree.

    Those get the least status of all their records. An item stays current only if every
    copy has it with the same customer, price and plan, and gets its lowest quantity.
    Any other item counts as ended. An amount that differs is unknown.
    """
    by_subscription = defaultdict(list)
    for record in records:
        by_subscription[record.subscription_id].append(record)
    settled, conflicting = [], []
    for subscription_id, rows in sorted(by_subscription.items()):
        if len(rows) == 1:
            settled += rows
            continue
        rows.sort(key=lambda record: (_content(record), record.item_id))
        copies = _copies(rows)
        if _agree(rows, copies):
            settled += [record for versions in copies[0].values() for record in versions.values()]
            continue
        conflicting.append(subscription_id)
        status = rows[0].status if len({row.customer_id for row in rows}) == 1 else "canceled"
        products = defaultdict(list)
        for row in rows:
            products[_product(row)].append(row)
        counts = []  # per copy: how many items it has of each product
        for copy in copies:
            named = [{_product(record) for record in versions.values()} for versions in copy.values()]
            counts.append(Counter(product for found in named if len(found) == 1 for product in found))
        for product, same in products.items():
            terms = {(row.unit_amount, row.currency, row.interval, row.interval_count)
                     for row in same if row.unit_amount is not None and row.currency}
            amount, currency, interval, interval_count = terms.pop() if len(terms) == 1 else (None, "", "month", 1)
            record = replace(same[0], status=status, quantity=min(row.quantity for row in same), unit_amount=amount,
                             currency=currency, interval=interval, interval_count=interval_count)
            numbers = [count[product] for count in counts]
            settled += [record] * min(numbers)
            settled += [replace(record, status="canceled")] * (max(1, *numbers) - min(numbers))
    return settled, conflicting


@dataclass(frozen=True, slots=True)
class AppEntitlementRecord:
    customer_id: str
    status: str
    plan_key: str = ""
    seats: int | None = None
    price_id: str = ""
    subscription_id: str = ""
    is_paid: bool = True

    def __post_init__(self):
        _check_access(self, ("active", "free", "inactive", "canceled", "disabled", "trialing", "past_due"))
        if self.seats is not None:
            _field("seats", _check_count, self.seats)
        if type(self.is_paid) is not bool:
            raise ValueError("Invalid is_paid")

    @classmethod
    def from_dict(cls, row):
        return cls(
            customer_id=_customer(row), status=row.get("status"),
            plan_key=row.get("plan_key") or row.get("plan") or "",
            seats=_number(row.get("seats", row.get("quantity"))),
            price_id=row.get("price_id") or "",
            subscription_id=row.get("subscription_id") or "",
            is_paid=_field("is_paid", _flag, row.get("is_paid", True)),
        )


@dataclass(frozen=True, slots=True)
class StripeWebhookRecord:
    endpoint_id: str
    status: str
    enabled_events: tuple[str, ...]
    total_deliveries: int | None = None
    failed_deliveries: int | None = None

    def __post_init__(self):
        identifier(self.endpoint_id, "we_")
        if self.status not in ("enabled", "disabled"):
            raise ValueError("Invalid endpoint status")
        if not isinstance(self.enabled_events, (list, tuple)):
            raise ValueError("Expected event list")
        events = tuple(event for event in (*REQUIRED_EVENTS, "*") if event in self.enabled_events)
        object.__setattr__(self, "enabled_events", events)
        for value in (self.total_deliveries, self.failed_deliveries):
            if value is not None:
                _check_count(value)

    @classmethod
    def from_dict(cls, row):
        return cls(
            row.get("endpoint_id") or row.get("id"), row.get("status"), row.get("enabled_events", []),
            _number(row.get("total_deliveries", row.get("deliveries"))),
            _number(row.get("failed_deliveries", row.get("failures"))),
        )


@dataclass(frozen=True, slots=True)
class StripePriceRecord:
    price_id: str
    active: bool
    unit_amount: int | None
    currency: str
    interval: str = "month"
    interval_count: int = 1
    is_free: bool = False

    def __post_init__(self):
        price_identifier(self.price_id)
        _check_terms(self)
        if type(self.active) is not bool or type(self.is_free) is not bool:
            raise ValueError("Invalid price flags")

    @classmethod
    def from_dict(cls, row):
        return cls(
            price_id=row.get("price_id") or row.get("id"),
            active=_flag(row.get("active", True)),
            is_free=_flag(row.get("is_free", row.get("allow_free", False))),
            **_terms(row),
        )


@dataclass(frozen=True, slots=True)
class StripeCouponRecord:
    coupon_id: str
    valid: bool
    percent_off: int | float | None
    max_redemptions: int | None = None

    def __post_init__(self):
        identifier(self.coupon_id)
        percent = self.percent_off
        if percent is not None and (type(percent) not in (int, float) or not 0 <= percent <= 100):
            raise ValueError("Invalid discount")
        if type(self.valid) is not bool:
            raise ValueError("Invalid coupon validity")
        if self.max_redemptions is not None:
            _check_count(self.max_redemptions)

    @classmethod
    def from_dict(cls, row):
        return cls(
            row.get("coupon_id") or row.get("id"),
            _flag(row.get("valid", row.get("active", True))),
            row.get("percent_off"), _number(row.get("max_redemptions")),
        )


@dataclass(frozen=True, slots=True)
class DriftFinding:
    category: str
    severity: str
    description_en: str
    description_ja: str
    action_en: str
    action_ja: str
    customer_id: str = ""
    subscription_id: str = ""
    price_id: str = ""
    endpoint_id: str = ""
    coupon_id: str = ""
    # None means exposure with no known price. Zero means no estimated loss.
    estimated_monthly_leak_cents: int | None = 0
    currency: str = ""


@dataclass(frozen=True, slots=True)
class AuditReport:
    status: str
    subscription_count: int
    entitlement_count: int
    category_counts: dict[str, int]
    estimated_monthly_leak_by_currency: dict[str, int]
    summary_en: str
    summary_ja: str
    findings: list[DriftFinding]
    elapsed_ms: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

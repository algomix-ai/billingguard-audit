"""GET-only Stripe list client. Prefer an rk_test_ or rk_live_ read-only key."""

import json
import re
import subprocess
import time
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .models import (
    StripeCouponRecord, StripePriceRecord, StripeWebhookRecord, billing_fields,
    identifier, subscription_records,
)


class StripeError(RuntimeError):
    """Safe to display. Never include a request, response body or exception text."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class StripeClient:
    def __init__(self, api_key: str, *, opener=None, sleep=time.sleep):
        if not re.fullmatch(r"(?:rk|sk)_(?:test|live)_[A-Za-z0-9_]+", api_key or ""):
            raise StripeError("Expected a Stripe key. Use a read-only restricted key.")
        self._key = api_key
        self.warnings = []
        if api_key.startswith("sk_"):
            self.warnings.append("Broad Stripe key (sk_). Use a read-only restricted key (rk_test_ or rk_live_).")
        self._open = opener or build_opener(_NoRedirect()).open
        self._sleep = sleep

    def _page(self, resource, params):
        url = "https://api.stripe.com/v1/" + resource + "?" + urlencode(params)
        request = Request(url, method="GET")
        request.add_unredirected_header("Authorization", "Bearer " + self._key)
        for attempt in range(4):
            try:
                with self._open(request, timeout=10) as response:
                    return json.loads(response.read(), object_hook=billing_fields)
            except HTTPError as error:
                error.close()
                if error.code != 429 or attempt == 3:
                    raise StripeError(f"Stripe GET failed (HTTP {error.code}).") from None
                retry = (error.headers or {}).get("Retry-After", "")
                delay = int(retry) if retry.isdigit() else 0
            except (OSError, HTTPException, ValueError, RecursionError):
                raise StripeError("Stripe GET failed or returned invalid JSON.") from None
            self._sleep(max(2 ** attempt, delay))

    def _list(self, resource, model, **filters):
        params = dict(filters, limit=100)
        records = []
        cursors = set()
        while True:
            page = self._page(resource, params)
            try:
                rows = page["data"]
                if not isinstance(rows, list):
                    raise ValueError
                if resource == "subscriptions":
                    records.extend(subscription_records(rows))
                else:
                    records.extend(model.from_dict(row) for row in rows)
                if not page.get("has_more"):
                    return records
                cursor = identifier(rows[-1]["id"])
                if cursor in cursors:
                    raise ValueError
                cursors.add(cursor)
                params["starting_after"] = cursor
            except (IndexError, KeyError, AttributeError, TypeError, ValueError):
                raise StripeError("Invalid or incomplete Stripe list response.") from None

    def list_subscriptions(self):
        return self._list("subscriptions", None, status="all")

    def list_webhook_endpoints(self):
        return self._list("webhook_endpoints", StripeWebhookRecord)

    def list_prices(self):
        return self._list("prices", StripePriceRecord, active="true")

    def list_coupons(self):
        return self._list("coupons", StripeCouponRecord)

    def snapshot(self):
        return dict(subscriptions=self.list_subscriptions(), webhooks=self.list_webhook_endpoints(),
                    prices=self.list_prices(), coupons=self.list_coupons())


class StripeCLIClient:
    """Read-only Stripe CLI client for a locally authenticated CLI session."""

    def __init__(self, *, cli_bin="stripe", runner=None):
        self._cli_bin = cli_bin
        self._run = runner or subprocess.run
        self.warnings = []

    def _page(self, resource, params):
        command = [self._cli_bin, "get", f"/v1/{resource}", "-d", "limit=100"]
        for key, value in params.items():
            command.extend(("-d", f"{key}={value}"))
        try:
            result = self._run(command, capture_output=True, text=True, timeout=30)
        except FileNotFoundError:
            raise StripeError("Stripe CLI is not installed or unavailable.") from None
        except (OSError, subprocess.TimeoutExpired):
            raise StripeError("Stripe CLI request failed.") from None
        except Exception:
            raise StripeError("Stripe CLI request failed.") from None
        if getattr(result, "returncode", 1) != 0:
            raise StripeError("Stripe CLI request failed.")
        stdout = getattr(result, "stdout", "")
        if not isinstance(stdout, str):
            raise StripeError("Stripe CLI returned invalid JSON.")
        start = stdout.find("{")
        if start < 0:
            raise StripeError("Stripe CLI returned invalid JSON.")
        try:
            return json.loads(stdout[start:], object_hook=billing_fields)
        except (TypeError, ValueError, RecursionError):
            raise StripeError("Stripe CLI returned invalid JSON.") from None

    def _list(self, resource, model, **filters):
        params = dict(filters)
        records = []
        cursors = set()
        while True:
            page = self._page(resource, params)
            try:
                rows = page["data"]
                if not isinstance(rows, list):
                    raise ValueError
                if resource == "subscriptions":
                    records.extend(subscription_records(rows))
                else:
                    records.extend(model.from_dict(row) for row in rows)
                if not page.get("has_more"):
                    return records
                cursor = identifier(rows[-1]["id"])
                if cursor in cursors:
                    raise ValueError
                cursors.add(cursor)
                params["starting_after"] = cursor
            except (IndexError, KeyError, AttributeError, TypeError, ValueError):
                raise StripeError("Invalid or incomplete Stripe CLI list response.") from None

    def list_subscriptions(self):
        return self._list("subscriptions", None, status="all")

    def list_webhook_endpoints(self):
        return self._list("webhook_endpoints", StripeWebhookRecord)

    def list_prices(self):
        return self._list("prices", StripePriceRecord, active="true")

    def list_coupons(self):
        return self._list("coupons", StripeCouponRecord)

    def snapshot(self):
        return dict(subscriptions=self.list_subscriptions(), webhooks=self.list_webhook_endpoints(),
                    prices=self.list_prices(), coupons=self.list_coupons())

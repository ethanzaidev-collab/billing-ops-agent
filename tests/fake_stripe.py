"""A stand-in for Stripe that behaves as its documentation says, for tests without a network and without an account.

It is strict in both directions. A request with a parameter that is not in Stripe's own description of the API
(tests/stripe_api.json) is refused. An answer is built field by field against the same description: a field that does not
exist there cannot be sent, and one that this stand-in has no value for is sent as null, as Stripe does. So the adapter
cannot come to rely on something that only exists here.

About idempotency keys it is as unhelpful as Stripe is allowed to be: they are forgotten after exactly 24 hours, an
error 500 is stored and repeated even when the work was done, and a request that is still running answers 409.
"""

from __future__ import annotations

import calendar
import json
import re
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

import httpx

from mocks.seed import add_months

API = json.loads((Path(__file__).parent / "stripe_api.json").read_text(encoding="utf-8"))
DAY = 86_400
ROUTES = [
    (method, re.compile(re.sub(r"\{\w+\}", r"([^/]+)", path) + "$"), f"{method} {path}")
    for method, path in (name.split(" ") for name in API["requests"])
]
EXPANDABLE = {"charge": {"refunds"}, "invoice": {"payments"}}


class Refusal(Exception):
    def __init__(self, status: int, code: str, kind: str = "invalid_request_error"):
        self.status, self.content = status, {"error": {"type": kind, "code": code, "message": "with customer data"}}


def seconds(day: str, hour: int = 12) -> int:
    return calendar.timegm(date.fromisoformat(day).timetuple()) + hour * 3600


def later(moment: int, months: int) -> int:
    day = datetime.fromtimestamp(moment, UTC)
    return seconds(add_months(day.date(), months).isoformat(), 0) + moment % DAY


def nested(pairs: list[tuple[str, str]]) -> dict[str, Any]:
    """items[0][price]=p becomes {"items": {"0": {"price": "p"}}}."""
    found: dict[str, Any] = {}
    for name, value in pairs:
        *path, last = re.findall(r"[^\[\]]+", name)
        place = found
        for part in path:
            place = place.setdefault(part, {})
        place[last] = value
    return found


class FakeStripe:
    def __init__(self, now: str = "2026-12-15"):
        self.now = seconds(now)
        self.kept: dict[str, dict[str, dict[str, Any]]] = {}
        self.keys: dict[str, tuple[int, str, int, dict[str, Any]]] = {}
        self.requests: list[tuple[str, str]] = []  # what arrived: ("POST /v1/refunds", key)
        self.trouble: list[tuple[str, str]] = []  # (operation, kind of trouble), used up one by one
        self.live = False
        self._number = 0

    # The wire ----------------------------------------------------------------------------------------------------------

    def transport(self) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            status, content, headers = self.answer(
                request.method, request.url.path, request.url.query.decode(), request.content.decode(), request.headers
            )
            if status == 0:
                raise httpx.ReadTimeout("the answer was lost", request=request)
            return httpx.Response(status, json=content, headers=headers)

        return httpx.MockTransport(handle)

    async def app(self, scope: dict, receive: Callable, send: Callable) -> None:
        """The same over HTTP, for tests with processes of their own."""
        if scope["type"] != "http":
            return
        body, more = b"", True
        while more:
            part = await receive()
            body, more = body + part.get("body", b""), part.get("more_body", False)
        headers = httpx.Headers(scope["headers"])
        status, content, extra = self.answer(
            scope["method"], scope["path"], scope["query_string"].decode(), body.decode(), headers
        )
        named = [(name.encode(), value.encode()) for name, value in extra.items()]
        await send({"type": "http.response.start", "status": status or 504, "headers": named})
        await send({"type": "http.response.body", "body": json.dumps(content).encode()})

    def answer(self, method: str, path: str, query: str, body: str, headers: Any) -> tuple[int, dict, dict[str, str]]:
        try:
            if not headers.get("Authorization", "").startswith("Basic "):
                raise Refusal(401, "api_key_missing")
            fits = [
                (name, found) for verb, pattern, name in ROUTES if verb == method and (found := pattern.match(path))
            ]
            if not fits:
                raise Refusal(404, "url_invalid")
            name, match = fits[0]
            pairs = parse_qsl(body if method == "POST" else query, keep_blank_values=True, strict_parsing=bool(body))
            self._check(name, pairs)
            key = headers.get("Idempotency-Key", "") if method == "POST" else ""
            self.requests.append((name, key))
            return self._once(name, key, repr((path, sorted(pairs))), match.groups(), nested(pairs))
        except Refusal as refusal:
            return refusal.status, refusal.content, {}

    @staticmethod
    def _check(name: str, pairs: list[tuple[str, str]]) -> None:
        takes = set(API["requests"][name]["takes"])
        for given, _ in pairs:
            parts = re.findall(r"[^\[\]]+", given)
            spelled = "".join("[]" if part.isdigit() else f".{part}" for part in parts).lstrip(".")
            if spelled not in takes and re.sub(r"\.[^.]+$", ".*", spelled) not in takes:
                raise Refusal(400, f"parameter_unknown: {spelled}")
        for needed in API["requests"][name]["needs"]:
            if not any(given == needed or given.startswith(f"{needed}[") for given, _ in pairs):
                raise Refusal(400, f"parameter_missing: {needed}")

    def _once(self, name: str, key: str, request: str, ids: tuple, data: dict) -> tuple[int, dict, dict[str, str]]:
        trouble = ""
        if self.trouble and self.trouble[0][0] == name:
            trouble = self.trouble.pop(0)[1]
        if trouble == "429":
            raise Refusal(429, "rate_limit")
        if trouble == "409":
            raise Refusal(409, "idempotency_key_in_use")
        if key and key in self.keys and self.now - self.keys[key][0] < DAY:
            _, first, status, content = self.keys[key]
            if first != request:
                raise Refusal(400, "", "idempotency_error")
            return status, content, {"Idempotent-Replayed": "true"}
        try:
            status, content = 200, {} if trouble == "500 before" else self._do(name, ids, data)
        except Refusal as refusal:
            status, content = refusal.status, refusal.content
        if trouble.startswith("500"):
            status, content = 500, {"error": {"type": "api_error", "message": "with customer data"}}
        if key:
            self.keys[key] = (self.now, request, status, json.loads(json.dumps(content)))
        return (0 if trouble == "answer lost" else status), content, {}

    # Objects -----------------------------------------------------------------------------------------------------------

    def new(self, kind: str, prefix: str, **values: Any) -> dict[str, Any]:
        self._number += 1
        described = API["objects"][kind]
        if "id" in described["has"]:
            values = {"id": f"{prefix}_3Fake{self._number:05d}aB", "object": kind.split(".")[-1], **values}
        if "created" in described["has"]:
            values.setdefault("created", self.now)
        if "livemode" in described["has"]:
            values["livemode"] = self.live
        if "metadata" in described["has"]:
            values["metadata"] = {k: v for k, v in (values.get("metadata") or {}).items() if v != ""}
        unknown = set(values) - set(described["has"])
        assert not unknown, f"Stripe's {kind} has no {unknown}"
        row = {name: values.get(name) for name in described["has"]}
        if "id" in row:
            self.kept.setdefault(kind, {})[row["id"]] = row
        return row

    def find(self, kind: str, one: str) -> dict[str, Any]:
        if one not in self.kept.get(kind, {}):
            raise Refusal(404, "resource_missing")
        return self.kept[kind][one]

    def all(self, kind: str) -> list[dict[str, Any]]:
        return list(self.kept.get(kind, {}).values())

    def listed(self, kind: str, data: dict[str, Any], **where: Any) -> dict[str, Any]:
        rows = [row for row in reversed(self.all(kind)) if all(row[name] == value for name, value in where.items())]
        if "starting_after" in data:
            rows = rows[[row["id"] for row in rows].index(data["starting_after"]) + 1 :]
        limit = int(data.get("limit", 10))
        expand = {name.removeprefix("data.") for name in data.get("expand", {}).values()}
        hidden = EXPANDABLE.get(kind, set()) - expand
        assert expand <= EXPANDABLE.get(kind, set()), f"{expand} cannot be expanded here"
        shown = [{name: value for name, value in row.items() if name not in hidden} for row in rows[:limit]]
        return {"object": "list", "data": shown, "has_more": len(rows) > limit, "url": ""}

    # What the operations do --------------------------------------------------------------------------------------------

    def _do(self, name: str, ids: tuple, data: dict[str, Any]) -> dict[str, Any]:
        match name:
            case "GET /v1/customers":
                return self.listed("customer", data, email=data["email"], test_clock=data.get("test_clock"))
            case "POST /v1/customers":
                values = {name: data.get(name) for name in ("name", "email", "test_clock")}
                paid_with = data.get("payment_method")
                person = self.new("customer", "cus", **values, metadata=data.get("metadata"))
                person["invoice_settings"] = {"default_payment_method": paid_with}
                return person
            case "GET /v1/customers/{customer}":
                return self.find("customer", ids[0])
            case "GET /v1/test_helpers/test_clocks":
                return self.listed("test_helpers.test_clock", data)
            case "POST /v1/test_helpers/test_clocks":
                frozen = {"frozen_time": int(data["frozen_time"]), "name": data.get("name"), "status": "ready"}
                return self.new("test_helpers.test_clock", "clock", **frozen, deletes_after=self.now + 30 * DAY)
            case "GET /v1/test_helpers/test_clocks/{test_clock}":
                return self.find("test_helpers.test_clock", ids[0])
            case "DELETE /v1/test_helpers/test_clocks/{test_clock}":
                self.find("test_helpers.test_clock", ids[0])
                del self.kept["test_helpers.test_clock"][ids[0]]
                gone = {row["id"] for row in self.all("customer") if row["test_clock"] == ids[0]}
                self.kept["customer"] = {k: row for k, row in self.kept["customer"].items() if k not in gone}
                return {"id": ids[0], "object": "test_helpers.test_clock", "deleted": True}
            case "POST /v1/test_helpers/test_clocks/{test_clock}/advance":
                return self._advance(self.find("test_helpers.test_clock", ids[0]), int(data["frozen_time"]))
            case "GET /v1/prices":
                return self.listed("price", data, type=data["type"])
            case "POST /v1/prices":
                every = {"interval": data["recurring"]["interval"], "interval_count": 1}
                values = {"unit_amount": int(data["unit_amount"]), "currency": data["currency"], "recurring": every}
                return self.new(
                    "price",
                    "price",
                    **values,
                    active=True,
                    type="recurring",
                    metadata=data.get("metadata"),
                    product="p",
                )
            case "GET /v1/subscriptions":
                assert data["status"] == "all"
                return self.listed("subscription", data, customer=data["customer"])
            case "POST /v1/subscriptions":
                return self._subscribe(data["customer"], data["items"]["0"]["price"])
            case "GET /v1/subscriptions/{subscription_exposed_id}":
                return self.find("subscription", ids[0])
            case "GET /v1/subscription_schedules":
                return self.listed("subscription_schedule", data, customer=data["customer"])
            case "GET /v1/subscription_schedules/{schedule}":
                return self.find("subscription_schedule", ids[0])
            case "POST /v1/subscription_schedules":
                return self._schedule(self.find("subscription", data["from_subscription"]))
            case "POST /v1/subscription_schedules/{schedule}":
                return self._reschedule(self.find("subscription_schedule", ids[0]), data)
            case "GET /v1/invoices":
                return self.listed("invoice", data, customer=data["customer"])
            case "GET /v1/charges":
                return self.listed("charge", data, customer=data["customer"])
            case "GET /v1/charges/{charge}":
                return {name: value for name, value in self.find("charge", ids[0]).items() if name != "refunds"}
            case "GET /v1/refunds":
                return self.listed("refund", data, charge=data["charge"])
            case "POST /v1/refunds":
                return self._refund(self.find("charge", data["charge"]), int(data["amount"]), data.get("metadata"))
            case "POST /v1/payment_intents":
                assert data["confirm"] == "true"
                made = self.pay(data["customer"], int(data["amount"]), metadata=data.get("metadata"))
                return self.find("payment_intent", made["payment_intent"])
        raise AssertionError(name)

    def clock_of(self, customer: str) -> dict[str, Any]:
        clock = self.find("customer", customer)["test_clock"]
        return self.find("test_helpers.test_clock", clock) if clock else {"frozen_time": self.now}

    def pay(self, customer: str, amount: int, status: str = "succeeded", metadata: Any = None) -> dict[str, Any]:
        done = status == "succeeded"
        when = self.clock_of(customer)["frozen_time"]
        intent = self.new("payment_intent", "pi", amount=amount, customer=customer, created=when, status=status)
        return self.new(
            "charge",
            "ch",
            **{"amount": amount, "amount_captured": amount * done, "amount_refunded": 0, "captured": done},
            **{"created": when, "currency": "usd", "customer": customer, "disputed": False, "paid": done},
            **{"payment_intent": intent["id"], "status": status, "refunded": False, "metadata": metadata},
            refunds={"object": "list", "data": [], "has_more": False, "url": ""},
        )

    def _bill(self, subscription: dict[str, Any], declined_first: bool = False) -> dict[str, Any]:
        [item] = subscription["items"]["data"]
        customer, price = subscription["customer"], item["price"]
        amount, when = price["unit_amount"], self.clock_of(customer)["frozen_time"]
        tries = [self.pay(customer, amount, "failed")] if declined_first else []
        tries.append(self.pay(customer, amount))
        payments = [
            self.new(
                "invoice_payment",
                "inpay",
                amount_requested=amount,
                currency="usd",
                is_default=True,
                payment={"type": "payment_intent", "payment_intent": charge["payment_intent"]},
                status="paid" if charge["paid"] else "canceled",
                status_transitions={"paid_at": when if charge["paid"] else None, "canceled_at": None},
            )
            for charge in tries
        ]
        period = {"start": item["current_period_start"], "end": item["current_period_end"]}
        pricing = {"type": "price_details", "price_details": {"price": price["id"], "product": "p"}}
        line = self.new("line_item", "il", amount=amount, currency="usd", period=period, pricing=pricing)
        return self.new(
            "invoice",
            "in",
            **{"customer": customer, "total": amount, "amount_paid": amount, "status": "paid", "currency": "usd"},
            # The invoice's own period is the one before: https://docs.stripe.com/api/invoices/object
            **{"created": when, "period_start": when - 30 * DAY, "period_end": when},
            lines={"object": "list", "data": [line], "has_more": False, "url": ""},
            payments={"object": "list", "data": payments, "has_more": False, "url": ""},
        )

    def _subscribe(self, customer: str, price: str) -> dict[str, Any]:
        cost, start = self.find("price", price), self.clock_of(customer)["frozen_time"]
        months = {"month": 1, "year": 12}[cost["recurring"]["interval"]]
        period = {"current_period_start": start, "current_period_end": later(start, months)}
        item = self.new("subscription_item", "si", price=cost, quantity=1, **period)
        subscription = self.new(
            "subscription",
            "sub",
            **{"customer": customer, "status": "active", "currency": "usd", "cancel_at_period_end": False},
            items={"object": "list", "data": [item], "has_more": False, "url": ""},
            start_date=start,
        )
        subscription["latest_invoice"] = self._bill(subscription)["id"]
        return subscription

    def _advance(self, clock: dict[str, Any], to: int) -> dict[str, Any]:
        for subscription in self.all("subscription"):
            if self.find("customer", subscription["customer"])["test_clock"] != clock["id"]:
                continue
            [item] = subscription["items"]["data"]
            months = {"month": 1, "year": 12}[item["price"]["recurring"]["interval"]]
            if to > later(clock["frozen_time"], 2 * months):
                raise Refusal(400, "more than two intervals at a time")
            while item["current_period_end"] <= to:
                clock["frozen_time"] = item["current_period_end"]
                item |= {
                    "current_period_start": item["current_period_end"],
                    "current_period_end": later(item["current_period_end"], months),
                }
                if subscription["schedule"]:
                    self._next_phase(subscription, item)
                subscription["latest_invoice"] = self._bill(subscription)["id"]
        clock["frozen_time"] = to
        return clock

    def _next_phase(self, subscription: dict[str, Any], item: dict[str, Any]) -> None:
        schedule = self.find("subscription_schedule", subscription["schedule"])
        for phase in schedule["phases"]:
            if phase["start_date"] == item["current_period_start"]:
                item["price"] = self.find("price", phase["items"][0]["price"])
                schedule["current_phase"] = {"start_date": phase["start_date"], "end_date": phase["end_date"]}

    def _phase(self, price: str, start: int, end: int) -> dict[str, Any]:
        one = self.new("subscription_schedule_configuration_item", "x", price=price, quantity=1, discounts=[])
        values = {"items": [one], "start_date": start, "end_date": end, "currency": "usd", "discounts": []}
        kind = "subscription_schedule_phase_configuration"
        return self.new(kind, "x", **values, add_invoice_items=[], proration_behavior="none")

    def _schedule(self, subscription: dict[str, Any]) -> dict[str, Any]:
        if subscription["schedule"]:
            raise Refusal(400, "the subscription has a schedule already")
        [item] = subscription["items"]["data"]
        start, end = item["current_period_start"], item["current_period_end"]
        schedule = self.new(
            "subscription_schedule",
            "sub_sched",
            **{"customer": subscription["customer"], "subscription": subscription["id"], "status": "active"},
            phases=[self._phase(item["price"]["id"], start, end)],
            current_phase={"start_date": start, "end_date": end},
            end_behavior="release",
        )
        subscription["schedule"] = schedule["id"]
        return schedule

    def _reschedule(self, schedule: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
        now, *coming = [data["phases"][number] for number in sorted(data["phases"])]
        start, end = int(now["start_date"]), int(now["end_date"])
        if start != schedule["current_phase"]["start_date"]:
            raise Refusal(400, "the current phase cannot begin at another time")
        phases = [self._phase(now["items"]["0"]["price"], start, end)]
        for phase in coming:
            months = {"month": 1, "year": 12}[phase["duration"]["interval"]] * int(phase["duration"]["interval_count"])
            phases.append(self._phase(phase["items"]["0"]["price"], end, later(end, months)))
            end = later(end, months)
        schedule["phases"] = phases
        schedule["metadata"] |= data.get("metadata", {})
        return schedule

    def _refund(self, charge: dict[str, Any], amount: int, metadata: Any) -> dict[str, Any]:
        if charge["amount_refunded"] + amount > charge["amount"]:
            raise Refusal(400, "charge_already_refunded")
        made = self.new(
            "refund",
            "re",
            **{"amount": amount, "charge": charge["id"], "currency": "usd", "status": "succeeded"},
            **{"payment_intent": charge["payment_intent"], "metadata": metadata},
        )
        charge["amount_refunded"] += amount
        charge["refunds"]["data"].insert(0, made)
        return made


def for_uvicorn() -> Callable:
    """uvicorn --factory tests.fake_stripe:for_uvicorn, for the sandbox run without a sandbox"""
    stripe = FakeStripe(datetime.now(UTC).date().isoformat())

    async def app(scope: dict, receive: Callable, send: Callable) -> None:
        await stripe.app(scope, receive, send)

    return app

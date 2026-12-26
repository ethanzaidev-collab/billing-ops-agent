"""Billing and payments from a Stripe sandbox, behind the same five addresses as the stand-in in mocks/app.py.

`StripeSandbox` is a transport for httpx. The agent does not know that it is there: `tools.World` asks for an account or
sends a refund as before, and this file turns that into calls of the Stripe API and the answers back. Mail still goes to
the local stand-in, so nothing is ever sent to anybody.

It works with test keys only and refuses everything else.

What Stripe promises about idempotency keys is less than what the agent needs, so three things are added:

- Stripe may forget a key after 24 hours, and a repeated request is then a new refund. An approval or an outage can take
  longer. So the key is also written into the refund, and before one is made the refunds of the charge are searched for it.
- Stripe stores an error 500 with its key and repeats it, also when the refund was made. The same search finds that refund.
- "409" can mean that the first request is still running. It is not a refusal then, but a reason to ask again later.

Written from https://docs.stripe.com/error-low-level, /api/idempotent_requests, /refunds and /billing/subscriptions/
subscription-schedules, and checked against Stripe's own description of the API (tests/stripe_api.json).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs

import httpx

from billops.tools import KeyConflict, ProviderUnavailable, ToolRefused

API = "https://api.stripe.com"
VERSION = "2026-09-30.endive"
TEST_KEYS = ("sk_test_", "rk_test_", "rkcs_test_")  # the last one is from "stripe sandbox create", without an account
CLOCK_NAME = "billing-ops-agent"  # customers of test clocks with this name are found as well
KEY, CHANGES = "billops_key", "billops_changes"  # what is written into the metadata of refunds and schedules
LIVE = ("active", "trialing", "past_due", "unpaid", "paused")
PAGES = 10  # of 100 rows each; whoever has more than that is a case for a person


def flat(value: Any, name: str = "") -> list[tuple[str, str]]:
    """Stripe takes forms: {"items": [{"price": "p"}]} becomes items[0][price]=p."""
    if isinstance(value, dict):
        return [pair for key, one in value.items() for pair in flat(one, f"{name}[{key}]" if name else key)]
    if isinstance(value, list):
        return [pair for number, one in enumerate(value) for pair in flat(one, f"{name}[{number}]")]
    return [(name, str(value).lower() if isinstance(value, bool) else str(value))]


def day_of(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, UTC).date().isoformat()


def ref(value: Any) -> str:
    """An id, whether Stripe sent the id or the whole object."""
    return value["id"] if isinstance(value, dict) else (value or "")


class StripeApi:
    """The few things needed to talk to Stripe safely. With a test key only."""

    def __init__(self, key: str, url: str = API, transport: httpx.AsyncBaseTransport | None = None):
        if not key.startswith(TEST_KEYS):
            raise SystemExit(f"STRIPE_TEST_KEY is not a test key. It has to begin with {', '.join(TEST_KEYS)}")
        if url != API and httpx.URL(url).host not in ("127.0.0.1", "localhost", "stripe.test"):
            raise SystemExit(f"The Stripe key is sent to {API} or to this machine, and nowhere else")
        self._http = httpx.AsyncClient(base_url=url, auth=(key, ""), timeout=20, transport=transport)

    async def close(self) -> None:
        await self._http.aclose()

    async def get(self, path: str, **params: Any) -> Any:
        return await self._call("GET", path, params=flat(params))

    async def post(self, path: str, key: str, **data: Any) -> Any:
        return await self._call("POST", path, key=key, data=dict(flat(data)))

    async def delete(self, path: str) -> Any:
        return await self._call("DELETE", path)

    async def rows(self, path: str, **params: Any) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        for _ in range(PAGES):
            page = await self.get(path, limit=100, **params, **({"starting_after": found[-1]["id"]} if found else {}))
            found += page["data"]
            if not page["has_more"]:
                return found
        raise ToolRefused(f"{path} has more rows than this adapter reads")

    async def _call(self, method: str, path: str, *, key: str | None = None, **kwargs: Any) -> Any:
        headers = {"Stripe-Version": VERSION, **({"Idempotency-Key": key} if key else {})}
        try:
            response = await self._http.request(method, f"/v1{path}", headers=headers, **kwargs)
        except httpx.TransportError as error:
            raise ProviderUnavailable(f"Stripe, {method} {path}: {type(error).__name__}") from error
        try:
            content = response.json()
        except json.JSONDecodeError as error:
            raise ProviderUnavailable(f"Stripe, {method} {path}: HTTP {response.status_code}, not JSON") from error
        if response.status_code >= 400:
            raise self._error(response, content, f"Stripe, {method} {path}: HTTP {response.status_code}")
        if content.get("livemode") or any(row.get("livemode") for row in content.get("data") or [] if row):
            raise SystemExit("Stripe answered with live data. This program is for a sandbox and stops here.")
        if response.headers.get("Idempotent-Replayed") == "true":
            content["replayed"] = True
        return content

    @staticmethod
    def _error(response: httpx.Response, content: dict[str, Any], where: str) -> Exception:
        """Which of the three kinds of failure it is. The text says the code, never the message: that can quote data."""
        error = content.get("error") or {}
        what = f"{where} {error.get('code') or error.get('type') or ''}".strip()
        if error.get("type") == "idempotency_error":
            return KeyConflict(what)
        status, again = response.status_code, response.headers.get("Stripe-Should-Retry")
        # 401 and 403: the key is wrong or may not do this. That is no fault of the ticket, so the ticket waits.
        if status in (401, 403, 409, 424, 429) or status >= 500 or again == "true":
            return ProviderUnavailable(what)
        return ToolRefused(what)


class StripeSandbox(httpx.AsyncBaseTransport):
    def __init__(self, api: StripeApi, mail: httpx.AsyncBaseTransport):
        self.api, self._mail = api, mail
        self._prices: dict[str, dict[str, Any]] = {}

    async def aclose(self) -> None:
        await self.api.close()
        await self._mail.aclose()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.strip("/").split("/")
        key = request.headers.get("Idempotency-Key", "")
        body: Callable[[], dict] = lambda: json.loads(request.content)  # noqa: E731
        match request.method, parts:
            case "GET", ["customers"]:
                answer: Any = await self.find(parse_qs(request.url.query.decode())["email"][0])
            case "GET", ["customers", customer, "account"]:
                answer = await self.account(customer)
            case "POST", ["refunds"]:
                answer = await self.refund(key, **body())
            case "POST", ["subscriptions", subscription, "plan-change"]:
                answer = await self.change_plan(key, subscription, **body())
            case _:
                return await self._mail.handle_async_request(request)  # mail stays on this machine
        return httpx.Response(200, json=answer)

    # Looking up --------------------------------------------------------------------------------------------------------

    async def find(self, email: str) -> list[dict[str, Any]]:
        """Stripe compares the address letter by letter, and leaves out customers of test clocks unless asked for them."""
        found = await self.api.rows("/customers", email=email)
        for clock in await self.api.rows("/test_helpers/test_clocks"):
            if clock["name"] == CLOCK_NAME:
                found += await self.api.rows("/customers", email=email, test_clock=clock["id"])
        return [{"id": row["id"], "name": row["name"] or "", "email": row["email"]} for row in found]

    async def prices(self) -> dict[str, dict[str, Any]]:
        """The prices that belong to a plan: those with a `plan` in their metadata."""
        if not self._prices:
            rows = await self.api.rows("/prices", type="recurring")
            self._prices = {
                row["id"]: {"plan": row["metadata"]["plan"], "active": row["active"], **row["recurring"]}
                for row in rows
                if row["metadata"].get("plan") and row["currency"] == "usd" and row["recurring"]["interval_count"] == 1
            }
        return self._prices

    async def price(self, one: Any) -> dict[str, Any]:
        known = (await self.prices()).get(ref(one))
        if known is None:
            raise ToolRefused("A price on this account belongs to none of our plans")
        return known

    async def account(self, customer: str) -> dict[str, Any]:
        person = await self.api.get(f"/customers/{customer}")
        if person.get("deleted"):
            raise ToolRefused("This customer was deleted")
        invoices, paid_by = await self._invoices(customer)
        return {
            "customer": {"id": person["id"], "name": person["name"] or "", "email": person["email"]},
            "subscription": await self._subscription(customer),
            "invoices": invoices,
            "charges": await self._charges(customer, {invoice["id"] for invoice in invoices}, paid_by),
        }

    async def _subscription(self, customer: str) -> dict[str, Any]:
        rows = await self.api.rows("/subscriptions", customer=customer, status="all")
        running = [row for row in rows if row["status"] in LIVE]
        rows = running or rows[:1]  # newest first: without a running one, the last they had
        if len(rows) != 1 or len(rows[0]["items"]["data"]) != 1:
            raise ToolRefused("This adapter takes customers with one subscription to one plan")
        row, item = rows[0], rows[0]["items"]["data"][0]
        price = await self.price(item["price"])
        planned, changes = None, 0
        for schedule in await self._schedules(customer, row["id"]):
            changes += int(schedule["metadata"].get(CHANGES, 0))
            if schedule["status"] == "active" and (coming := self._coming(schedule)):
                planned = (await self.price(coming["items"][0]["price"]))["plan"]
        return {
            "id": row["id"],
            "customer_id": ref(row["customer"]),
            "plan": price["plan"],
            "interval": price["interval"],
            "period_start": day_of(item["current_period_start"]),
            "period_end": day_of(item["current_period_end"]),
            "scheduled_plan": planned,
            "change_count": changes,
        }

    async def _schedules(self, customer: str, subscription: str) -> list[dict[str, Any]]:
        rows = await self.api.rows("/subscription_schedules", customer=customer)
        return [row for row in rows if subscription in (ref(row["subscription"]), row["released_subscription"])]

    @staticmethod
    def _coming(schedule: dict[str, Any]) -> dict[str, Any] | None:
        now = (schedule["current_phase"] or {}).get("start_date", 0)
        later = [phase for phase in schedule["phases"] if phase["start_date"] > now]
        return later[-1] if later else None

    async def _invoices(self, customer: str) -> tuple[list[dict[str, Any]], dict[str, tuple[str, int | None]]]:
        """The invoices, and for each payment intent the invoice it belongs to and when it was paid."""
        rows, paid_by = [], {}
        for row in await self.api.rows("/invoices", customer=customer, expand=["data.payments"]):
            if row["status"] in ("draft", "void"):
                continue
            lines = [
                line for line in row["lines"]["data"] if line["pricing"] and line["pricing"]["type"] == "price_details"
            ]
            if not lines:
                continue
            line = max(lines, key=lambda one: one["period"]["end"])
            price = await self.price(line["pricing"]["price_details"]["price"])
            rows.append(
                {
                    "id": row["id"],
                    "customer_id": ref(row["customer"]),
                    "plan": price["plan"],
                    "interval": price["interval"],
                    "amount_cents": row["total"],
                    "period_start": day_of(line["period"]["start"]),
                    "period_end": day_of(line["period"]["end"]),
                }
            )
            for payment in row["payments"]["data"]:
                if payment["payment"]["type"] == "payment_intent":
                    when = payment["status_transitions"]["paid_at"]
                    paid_by[ref(payment["payment"]["payment_intent"])] = (row["id"], when)
        return rows, paid_by

    async def _charges(
        self, customer: str, invoices: set[str], paid_by: dict[str, tuple[str, int | None]]
    ) -> list[dict[str, Any]]:
        """The payments of invoices. A payment made outside of one can name its invoice in its metadata."""
        rows = []
        for row in await self.api.rows("/charges", customer=customer, expand=["data.refunds"]):
            invoice, when = paid_by.get(ref(row["payment_intent"]), (row["metadata"].get("invoice", ""), None))
            if invoice not in invoices:
                continue
            if row["currency"] != "usd":
                raise ToolRefused("A payment on this account is not in US dollars")
            rows.append(
                {
                    "id": row["id"],
                    "invoice_id": invoice,
                    "customer_id": ref(row["customer"]),
                    "amount_cents": row["amount"],
                    "charged_on": day_of(when if when and row["status"] == "succeeded" else row["created"]),
                    "status": row["status"] if row["captured"] or row["status"] != "succeeded" else "pending",
                    "refunded_cents": row["amount_refunded"],
                    "refund_count": len(row["refunds"]["data"]),  # with those that failed: the next needs a new key
                }
            )
        return sorted(rows, key=lambda one: (one["charged_on"], one["id"]))

    # Carrying out ------------------------------------------------------------------------------------------------------

    async def refund(self, key: str, charge_id: str, amount_cents: int) -> dict[str, Any]:
        for row in await self.api.rows("/refunds", charge=charge_id):
            if row["metadata"].get(KEY) == key:
                if row["amount"] != amount_cents:
                    raise KeyConflict("This key was used for a refund of another amount")
                return self._refunded(row, repeat=True)
        charge = await self.api.get(f"/charges/{charge_id}")
        if charge["disputed"]:
            # The bank may be giving the money back at this moment. A refund on top could pay it twice.
            raise ToolRefused("The customer's bank has opened a dispute about this payment")
        made = await self.api.post("/refunds", key, charge=charge_id, amount=amount_cents, metadata={KEY: key})
        return self._refunded(made, repeat=made.get("replayed", False))

    @staticmethod
    def _refunded(row: dict[str, Any], repeat: bool) -> dict[str, Any]:
        """Pending is on its way. Anything else that is not done must not be told to the customer as if it were."""
        if row["status"] not in ("succeeded", "pending"):
            raise ToolRefused(f"The refund is {row['status']}")
        return {"id": row["id"], "charge_id": ref(row["charge"]), "amount_cents": row["amount"], "repeat": repeat}

    async def change_plan(self, key: str, subscription: str, target_plan: str, effective_on: str) -> dict[str, Any]:
        """The new plan starts with the next period, which Stripe does through a schedule. Two requests are needed: one
        that puts the subscription under a schedule, which changes nothing yet, and one that adds the second phase."""
        row = await self.api.get(f"/subscriptions/{subscription}")
        [item] = row["items"]["data"]
        if row["status"] not in LIVE or row["cancel_at_period_end"] or row["cancel_at"]:
            raise ToolRefused("This subscription is ending")
        done = {"subscription_id": subscription, "target_plan": target_plan, "effective_on": effective_on}
        changes = 0
        for schedule in await self._schedules(ref(row["customer"]), subscription):
            changes += int(schedule["metadata"].get(CHANGES, 0))
            if schedule["metadata"].get(KEY) == key:
                coming = self._coming(schedule)
                if coming and (await self.price(coming["items"][0]["price"]))["plan"] != target_plan:
                    raise KeyConflict("This key was used for a change to another plan")
                return {**done, "repeat": True}
        if day_of(item["current_period_end"]) != effective_on:
            raise ToolRefused("The subscription has been renewed in the meantime")
        now = await self.price(item["price"])
        targets = [
            one
            for one, price in (await self.prices()).items()
            if (price["plan"], price["interval"], price["active"]) == (target_plan, now["interval"], True)
        ]
        if len(targets) != 1:
            raise ToolRefused(f"There is no single price for {target_plan}, paid by the {now['interval']}")
        schedule = (
            await self.api.get(f"/subscription_schedules/{ref(row['schedule'])}")
            if row["schedule"]
            else await self.api.post("/subscription_schedules", f"{key}:schedule", from_subscription=subscription)
        )
        phase = next(p for p in schedule["phases"] if p["start_date"] == schedule["current_phase"]["start_date"])
        if any(phase.get(name) for name in ("discounts", "add_invoice_items", "default_tax_rates", "trial_end")):
            # An update replaces the phase, and what is not sent again is lost. A person should do this one.
            raise ToolRefused("This subscription has a discount, a trial or its own tax rates")
        quantity = phase["items"][0].get("quantity", 1)
        await self.api.post(
            f"/subscription_schedules/{schedule['id']}",
            key,
            end_behavior="release",
            proration_behavior="none",
            metadata={KEY: key, CHANGES: int(schedule["metadata"].get(CHANGES, 0)) + 1},
            phases=[
                {
                    "items": [{"price": ref(phase["items"][0]["price"]), "quantity": quantity}],
                    "start_date": phase["start_date"],
                    "end_date": item["current_period_end"],
                    "proration_behavior": "none",
                },
                {
                    "items": [{"price": targets[0], "quantity": quantity}],
                    "duration": {"interval": now["interval"], "interval_count": 1},
                    "proration_behavior": "none",
                },
            ],
        )
        return {**done, "repeat": False}

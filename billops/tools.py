"""Everything the agent can do to the outside world.

`CustomerTools` is bound to one customer when it is created. Its methods take no customer argument, and each one checks
that what it is asked to touch belongs to that customer. The limit is here, not in a prompt.
"""

from __future__ import annotations

import re
from typing import Any

import httpx

from billops import faults
from billops.policy import Action


class ToolRefused(Exception):
    """The request was wrong, here or in the eyes of the provider. Trying again will not help."""


class KeyConflict(ToolRefused):
    """The key was used before, for a request that was not the same. What was asked then has happened, this has not."""


class ProviderUnavailable(Exception):
    """No usable answer. The request may or may not have been carried out, so only the same key may be sent again."""


class World:
    """HTTP access to billing, payments and mail."""

    def __init__(self, client: httpx.AsyncClient):
        self._client = client

    async def call(self, method: str, path: str, *, key: str | None = None, **kwargs: Any) -> Any:
        headers = {"Idempotency-Key": key} if key else {}
        # The path without its ids: "/customers/account"
        moment = f"{faults.node.get()}: {method} " + re.sub(r"/[a-z]+_\w+", "", path)
        faults.point(f"{moment} about to be sent")
        try:
            response = await self._client.request(method, path, headers=headers, **kwargs)
        except httpx.TransportError as error:
            raise ProviderUnavailable(f"{method} {path}: {type(error).__name__}") from error
        faults.point(f"{moment} answered")
        if response.status_code >= 500 or response.status_code == 429:
            raise ProviderUnavailable(f"{method} {path}: HTTP {response.status_code}")
        if response.status_code == 409 and key:
            raise KeyConflict(f"{method} {path}: this key was used for another request")
        if response.status_code >= 400:
            raise ToolRefused(f"{method} {path}: HTTP {response.status_code}")
        return response.json()

    async def find_customer(self, email: str) -> dict[str, Any] | None:
        found = await self.call("GET", "/customers", params={"email": email.strip().lower()})
        return found[0] if len(found) == 1 else None


class CustomerTools:
    def __init__(self, world: World, customer_id: str):
        self._world = world
        self._customer_id = customer_id

    async def account(self) -> dict[str, Any]:
        account = await self._world.call("GET", f"/customers/{self._customer_id}/account")
        owners = {account["customer"]["id"], account["subscription"]["customer_id"]}
        owners |= {row["customer_id"] for row in account["invoices"] + account["charges"]}
        if owners != {self._customer_id}:
            raise ToolRefused("Billing returned rows of another customer")
        return account

    async def carry_out(self, action: Action) -> dict[str, Any]:
        account = await self.account()
        if action.type == "refund":
            if action.charge_id not in {charge["id"] for charge in account["charges"]}:
                raise ToolRefused("That charge does not belong to this customer")
            path = "/refunds"
            body: dict[str, Any] = {"charge_id": action.charge_id, "amount_cents": action.amount_cents}
        else:
            if action.subscription_id != account["subscription"]["id"]:
                raise ToolRefused("That subscription does not belong to this customer")
            path = f"/subscriptions/{action.subscription_id}/plan-change"
            body = {"target_plan": action.target_plan, "effective_on": action.effective_on}
        answer = await self._world.call("POST", path, key=action.idempotency_key, json=body)
        return answer

    async def send_mail(self, key: str, subject: str, body: str) -> dict[str, Any]:
        """Only ever to the address on file. There is no parameter for a recipient."""
        recipient = (await self.account())["customer"]["email"]
        message = {"recipient": recipient, "subject": subject, "body": body}
        try:
            answer = await self._world.call("POST", "/mail", key=key, json=message)
        except KeyConflict:
            # The reply went out before a crash, and the address on file has changed since. One reply is enough.
            answer = {"repeat": True}
        return answer

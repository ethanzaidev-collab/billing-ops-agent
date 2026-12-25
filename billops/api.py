"""The HTTP interface: tickets come in, reviewers decide, everybody signed in can look.

It never runs a ticket. It stores what was sent and a worker does the rest. Who is asking is known by their token alone;
no request has a field for it.
"""

from __future__ import annotations

import json
import time
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from billops import rehearsal
from billops.runner import NotAccepted, NotFound, Runner, Ticket, cost_of, open_runner

bearer = HTTPBearer(auto_error=False)


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    verdict: Literal["approve", "reject"]
    proposal: str = Field(min_length=16, max_length=16)
    amount_cents: int | None = Field(default=None, gt=0)
    note: str = Field(default="", max_length=500)


class RehearsalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    checkpoint_id: str = Field(max_length=100)
    changes: rehearsal.PolicyChanges = rehearsal.PolicyChanges()
    assume: Literal["approve", "reject"] | None = None


def get_runner(request: Request) -> Runner:
    return request.app.state.runner


Desk = Annotated[Runner, Depends(get_runner)]


def signed_in(role: str):
    async def check(runner: Desk, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> str:
        person = await runner.who_is(credentials.credentials) if credentials else None
        if person is None:
            raise HTTPException(401, "Sign in first", {"WWW-Authenticate": "Bearer"})
        if person["role"] != role:
            raise HTTPException(403, "Your token is not for this")
        return person["person"]

    return Depends(check)


Reviewer = Annotated[str, signed_in("reviewer")]
Intake = Annotated[str, signed_in("intake")]


def create_app(runner: Runner | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if runner is not None:
            app.state.runner = runner
            yield
            return
        async with open_runner() as opened:
            app.state.runner = opened
            yield

    app = FastAPI(title="Billing Ops Agent", lifespan=lifespan)

    @app.exception_handler(NotAccepted)
    async def refused(_: Request, error: NotAccepted) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, 404 if isinstance(error, NotFound) else 409)

    @app.get("/api/health")
    async def health() -> dict[str, bool]:
        return {"ok": True}

    @app.post("/api/tickets", status_code=202)
    async def take_in(ticket: Ticket, runner: Desk, _: Intake) -> dict[str, Any]:
        return {"id": ticket.id, "new": await runner.accept(ticket)}

    @app.get("/api/tickets")
    async def tickets(runner: Desk, _: Reviewer) -> list[dict[str, Any]]:
        return [overview(row) for row in await runner.store.tickets()]

    @app.get("/api/tickets/{ticket_id}")
    async def ticket(ticket_id: str, runner: Desk, _: Reviewer) -> dict[str, Any]:
        row = await runner.known(ticket_id)
        snapshot = await runner.snapshot(ticket_id)
        steps = snapshot.values.get("steps", [])
        question = snapshot.interrupts[0] if snapshot.interrupts else None
        if question and await runner.store.answer(ticket_id, question.id):
            question = None  # answered, a worker is about to carry on
        return {
            **overview(row),
            "ticket": json.loads(row["content"]),
            "steps": steps,
            "events": await runner.store.events(ticket_id),
            "reply": snapshot.values.get("reply"),
            "approval": question.value if question else None,
            "cost": cost_of(steps),
        }

    @app.post("/api/tickets/{ticket_id}/decision", status_code=202)
    async def decide(ticket_id: str, body: DecisionRequest, runner: Desk, reviewer: Reviewer) -> dict[str, bool]:
        await runner.decide(ticket_id, reviewer, body.verdict, body.proposal, body.amount_cents, body.note)
        return {"accepted": True}

    @app.post("/api/tickets/{ticket_id}/retry", status_code=202)
    async def retry(ticket_id: str, runner: Desk, reviewer: Reviewer) -> dict[str, bool]:
        await runner.retry(ticket_id, reviewer)
        return {"accepted": True}

    @app.get("/api/approvals")
    async def approvals(runner: Desk, reviewer: Reviewer) -> list[dict[str, Any]]:
        """What waits for the person asking. Read from the checkpoints, not from the summaries."""
        waiting = []
        for row in await runner.store.tickets():
            if row["queue"] == "idle" and json.loads(row["summary"]).get("status") == "waiting":
                snapshot = await runner.snapshot(row["id"])
                if snapshot.interrupts and snapshot.interrupts[0].value["reviewer"] == reviewer:
                    waiting.append({"ticket_id": row["id"], **snapshot.interrupts[0].value})
        return waiting

    @app.get("/api/tickets/{ticket_id}/checkpoints")
    async def checkpoints(ticket_id: str, runner: Desk, _: Reviewer) -> list[dict[str, Any]]:
        return [rehearsal.outline(snapshot) for snapshot in await rehearsal.history(runner, ticket_id)]

    @app.get("/api/tickets/{ticket_id}/checkpoints/{checkpoint_id}")
    async def checkpoint(ticket_id: str, checkpoint_id: str, runner: Desk, _: Reviewer) -> dict[str, Any]:
        for snapshot in await rehearsal.history(runner, ticket_id):
            if rehearsal.checkpoint_id(snapshot) == checkpoint_id:
                return {**rehearsal.outline(snapshot), "values": snapshot.values}
        raise NotFound(f"Ticket {ticket_id} has no checkpoint {checkpoint_id}")

    @app.post("/api/tickets/{ticket_id}/rehearsals")
    async def rehearse(ticket_id: str, body: RehearsalRequest, runner: Desk, reviewer: Reviewer) -> dict[str, Any]:
        return await rehearsal.rehearse(runner, ticket_id, body.checkpoint_id, body.changes, reviewer, body.assume)

    @app.get("/api/tickets/{ticket_id}/rehearsals")
    async def rehearsals(ticket_id: str, runner: Desk, _: Reviewer) -> list[dict[str, Any]]:
        await runner.known(ticket_id)
        return await runner.store.rehearsals(ticket_id)

    @app.get("/api/stats")
    async def stats(runner: Desk, _: Reviewer) -> dict[str, Any]:
        rows = [overview(row) for row in await runner.store.tickets()]
        costs = [row["cost_microusd"] for row in rows]
        return {
            "tickets": len(rows),
            "by_status": Counter(row["status"] for row in rows),
            "by_situation": Counter(row["situation"] for row in rows if row["status"] == "done"),
            "refunded_cents": sum(row["refunded_cents"] for row in rows),
            "input_tokens": sum(row["input_tokens"] for row in rows),
            "output_tokens": sum(row["output_tokens"] for row in rows),
            "cost_microusd": None if None in costs else sum(costs),
        }

    return app


def overview(row: dict[str, Any]) -> dict[str, Any]:
    """One line of the list. `summary` is as old as the last time a worker put the ticket down."""
    empty = {"status": "new", "situation": "", "suspicious": False, "waiting_for": None, "proposal": None}
    empty |= {"refunded_cents": 0, "model_calls": 0, "input_tokens": 0, "output_tokens": 0, "cost_microusd": 0}
    summary = {**empty, **json.loads(row["summary"])}
    if row["queue"] in ("failed", "erasing"):
        summary["status"] = row["queue"]
    elif row["queue"] == "ready":
        summary["status"] = "working" if row["lease_until"] > time.time() else "queued"
    content = json.loads(row["content"])
    return {
        "id": row["id"],
        "subject": content["subject"],
        "sender": content["sender"],
        "received_on": content["received_on"],
        "failures": row["failures"],
        "last_error": row["last_error"],
        **summary,
    }

"""The HTTP interface: tickets come in, reviewers decide, everybody signed in can look.

It never runs a ticket. It stores what was sent and a worker does the rest. Who is asking is known by their token alone;
no request has a field for it.

A program sends its token in the Authorization header. The web page trades it for a cookie that scripts cannot read and
that other sites cannot send along. On top of that, whatever changes something needs a header no form can set.
"""

from __future__ import annotations

import json
import time
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from billops import rehearsal
from billops.runner import Answer, NotAccepted, NotFound, Runner, Ticket, cost_of, open_runner, status_of
from billops.settings import DEFAULT_MODELS, ROOT, Settings

bearer = HTTPBearer(auto_error=False)
COOKIE = "billops"
PAGE = ROOT / "web" / "dist"
RESULTS = ROOT / "evals" / "results"
HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; img-src 'self'; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    verdict: Literal["approve", "reject"]
    proposal: str = Field(min_length=16, max_length=16)
    amount_cents: int | None = Field(default=None, gt=0)
    note: str = Field(default="", max_length=500)


class SignIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=1, max_length=200)


class RehearsalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    checkpoint_id: str = Field(max_length=100)
    changes: rehearsal.PolicyChanges = rehearsal.PolicyChanges()
    assume: Literal["approve", "reject"] | None = None


def get_runner(request: Request) -> Runner:
    return request.app.state.runner


Desk = Annotated[Runner, Depends(get_runner)]


def signed_in(role: str):
    async def check(
        request: Request, runner: Desk, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]
    ) -> str:
        token = credentials.credentials if credentials else request.cookies.get(COOKIE, "")
        if not credentials and request.method != "GET" and request.headers.get("X-Billops") != "page":
            raise HTTPException(401, "Sign in first", {"WWW-Authenticate": "Bearer"})
        person = await runner.who_is(token) if token else None
        if person is None:
            raise HTTPException(401, "Sign in first", {"WWW-Authenticate": "Bearer"})
        if person["role"] != role:
            raise HTTPException(403, "Your token is not for this")
        return person["person"]

    return Depends(check)


Reviewer = Annotated[str, signed_in("reviewer")]
Intake = Annotated[str, signed_in("intake")]


def hand_over(request: Request, response: Response, token: str) -> None:
    secure = request.url.scheme == "https"
    response.set_cookie(COOKIE, token, httponly=True, samesite="strict", secure=secure, path="/api")


def create_app(
    runner: Runner | None = None, playground: Any = None, hosts: tuple[str, ...] = Settings.allowed_hosts
) -> FastAPI:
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

    @app.middleware("http")
    async def guarded(request: Request, call_next: Any) -> Response:
        response = await call_next(request)
        if not request.url.path.startswith(("/docs", "/openapi")):  # the generated docs load a script from elsewhere
            for name, value in HEADERS.items():
                response.headers.setdefault(name, value)
        if request.url.path.startswith("/api"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    # A page elsewhere can point its own address at this machine. To the browser it then has the same origin as the
    # desk, and neither the cookie nor the header rule stops it. The name it was called by does.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(hosts), www_redirect=False)

    @app.get("/api/session")
    async def session(request: Request, runner: Desk) -> dict[str, Any]:
        """What the page needs to know before anybody has signed in."""
        token = request.cookies.get(COOKIE, "")
        person = await runner.who_is(token) if token else None
        return {
            "person": person["person"] if person and person["role"] == "reviewer" else None,
            "offline": runner.model_name == DEFAULT_MODELS["offline"],
            "model": runner.model_name,
            "playground": runner.deps.rota.reviewers if playground else None,
        }

    @app.post("/api/session")
    async def sign_in(body: SignIn, request: Request, response: Response, runner: Desk) -> dict[str, str]:
        person = await runner.who_is(body.token.strip())
        if person is None or person["role"] != "reviewer":
            raise HTTPException(401, "That is not a reviewer's token")
        hand_over(request, response, body.token.strip())
        return {"person": person["person"]}

    @app.delete("/api/session")
    async def sign_out(response: Response) -> dict[str, bool]:
        response.delete_cookie(COOKIE, path="/api")
        return {"signed_out": True}

    @app.get("/api/health")
    async def health() -> dict[str, bool]:
        return {"ok": True}

    @app.post("/api/tickets", status_code=202)
    async def take_in(ticket: Ticket, runner: Desk, _: Intake) -> dict[str, Any]:
        return {"id": ticket.id, "new": await runner.accept(ticket)}

    @app.post("/api/tickets/{ticket_id}/answers", status_code=202)
    async def take_answer(ticket_id: str, answer: Answer, runner: Desk, _: Intake) -> dict[str, Any]:
        """The customer's answer to a question of ours. Which ticket it belongs to is for the mail system to know."""
        return {"id": answer.id, "new": await runner.answer(ticket_id, answer)}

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
        approval = question.value if question and question.value["kind"] == "approval" else None
        asked = None
        if question and question.value["kind"] == "answer":
            await runner.read_clock()
            left = question.value["due_at"] - runner.clock.now().timestamp()
            asked = {**question.value["asked"], "seconds_left": left}
        return {
            **overview(row),
            "ticket": json.loads(row["content"]),
            "customer": snapshot.values.get("customer") or None,
            "steps": steps,
            "events": await runner.store.events(ticket_id),
            "reply": snapshot.values.get("reply"),
            "approval": approval,
            "asked": asked,
            "answers": [
                {"received_on": answer["received_on"], "body": answer["body"]}
                for answer in snapshot.values.get("answers", [])
            ],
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
                if status_of(snapshot) == "waiting" and snapshot.interrupts[0].value["reviewer"] == reviewer:
                    question, ticket = snapshot.interrupts[0].value, snapshot.values["ticket"]
                    left = question["due_at"] - runner.clock.now().timestamp() if question["due_at"] else None
                    waiting.append(
                        {
                            "ticket_id": row["id"],
                            **question,
                            "seconds_left": left,
                            "passes_to": runner.deps.rota.next(ticket, after=reviewer),
                            "customer": snapshot.values["customer"]["name"],
                            "ticket": ticket,
                        }
                    )
        return waiting

    @app.get("/api/decisions")
    async def decisions(runner: Desk, _: Reviewer) -> list[dict[str, Any]]:
        """What became of earlier questions, the latest first: answers, approvals passed on, attempts not accepted."""
        found = []
        for row in await runner.store.tickets():
            values = (await runner.snapshot(row["id"])).values
            found += [
                {"ticket_id": row["id"], "at": step["at"], "what": step["what"], "note": step.get("note", "")}
                for step in values.get("steps", [])
                if step["node"] == "approval"
            ]
            for event in await runner.store.events(row["id"]):
                at = datetime.fromtimestamp(event["at"], UTC).isoformat(timespec="seconds")
                found.append({"ticket_id": row["id"], "at": at, "what": f"{event['who']}: {event['what']}", "note": ""})
        return sorted(found, key=lambda entry: entry["at"], reverse=True)[:100]

    @app.get("/api/policy")
    async def policy(runner: Desk, _: Reviewer) -> dict[str, Any]:
        rules = runner.deps.policy
        clauses = [{"title": clause.title, "text": rules.text(name)} for name, clause in rules.clauses.items()]
        return {**rules.model_dump(exclude={"clauses"}), "clauses": clauses}

    @app.get("/api/quality")
    async def quality(_: Reviewer) -> dict[str, Any]:
        """The stored results of the evaluation and of the fault runs, as far as they are there."""
        blind, kills = RESULTS / "blind.json", RESULTS / "faults.json"
        found: dict[str, Any] = {"blind": json.loads(blind.read_text()) if blind.exists() else None, "faults": None}
        if kills.exists():
            report = json.loads(kills.read_text())
            kinds: dict[str, list[int]] = {}
            for cell in report["cells"]:
                count = kinds.setdefault(cell["kind"], [0, 0])
                count[0] += not cell["problem"]
                count[1] += 1
            repeats = sum(cell["repeated_requests"] > 0 for cell in report["cells"])
            found["faults"] = {"databases": report["databases"], "kinds": kinds, "sent_again": repeats}
        return found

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

    if playground:
        playground.add_routes(app)
    if PAGE.is_dir():
        app.mount("/", StaticFiles(directory=PAGE, html=True))
    return app


def overview(row: dict[str, Any]) -> dict[str, Any]:
    """One line of the list. `summary` is as old as the last time a worker put the ticket down."""
    empty = {"status": "new", "situation": "", "waiting_for": None, "proposal": None}
    empty |= {"suspicious": False, "passed_on": False}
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

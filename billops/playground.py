"""The whole thing in a browser, with fresh synthetic data: `python -m billops playground`.

Starts the outside world, the interface and one worker, each as a process of its own, and adds a few controls that a
real installation must not have: signing in with a click, sending the demo tickets, moving the clock, and killing the
worker right after the payment provider has taken a refund.
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import uuid
from contextlib import suppress
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from billops import faults
from billops.api import PAGE, Desk, Reviewer, create_app, hand_over
from billops.demo import start_world
from billops.runner import Answer, NotFound, Ticket, open_runner
from mocks import seed

MOMENT = "execute: POST /refunds answered"


class Person(BaseModel):
    model_config = ConfigDict(extra="forbid")

    person: str = Field(max_length=200)


class DemoTicket(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(max_length=40)


class DemoAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(max_length=40)
    body: str = Field(min_length=1, max_length=2000)


class WorkerOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order: Literal["start", "kill_in_next_refund"]


class Hours(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hours: float = Field(gt=0, le=24 * 30)


class Playground:
    def __init__(self, env: dict[str, str], world_url: str, tickets: list[Ticket]):
        self.env, self.world_url = env, world_url
        self.tickets = {ticket.id: ticket for ticket in tickets}
        self.worker: subprocess.Popen | None = None
        self.armed = False

    def start_worker(self, crash_at: str = "") -> None:
        self.stop_worker()
        self.armed = bool(crash_at)
        env = {**self.env, "BILLOPS_CRASH_AT": crash_at}
        self.worker = subprocess.Popen([sys.executable, "-m", "billops", "work"], env=env)

    def stop_worker(self) -> None:
        if self.worker and self.worker.poll() is None:
            self.worker.send_signal(signal.SIGTERM)
            with suppress(subprocess.TimeoutExpired):
                self.worker.wait(10)
            if self.worker.poll() is None:
                self.worker.kill()
                self.worker.wait()

    def worker_state(self) -> str:
        code = self.worker.poll() if self.worker else 0
        if code is None:
            return "armed" if self.armed else "running"
        return "killed" if code == faults.EXIT_CODE else "stopped"

    def add_routes(self, app: FastAPI) -> None:
        @app.post("/api/playground/sign-in")
        async def sign_in(body: Person, request: Request, response: Response, runner: Desk) -> dict[str, str]:
            if request.headers.get("X-Billops") != "page":
                raise HTTPException(401, "Only from the page")
            hand_over(request, response, await runner.issue_token(body.person))
            return {"person": body.person}

        @app.get("/api/playground")
        async def state(runner: Desk, _: Reviewer) -> dict[str, Any]:
            await runner.read_clock()
            sent = {row["id"] for row in await runner.store.tickets()}
            async with httpx.AsyncClient(base_url=self.world_url, timeout=5) as client:
                ledger = (await client.get("/ledger")).json()
            return {
                "worker": self.worker_state(),
                "hours_ahead": runner.clock.offset.total_seconds() / 3600,
                "tickets": [
                    {"id": ticket.id, "subject": ticket.subject, "sent": ticket.id in sent}
                    for ticket in self.tickets.values()
                ],
                "ledger": ledger,
            }

        @app.post("/api/playground/tickets", status_code=202)
        async def send(body: DemoTicket, runner: Desk, _: Reviewer) -> dict[str, bool]:
            if body.id not in self.tickets:
                raise NotFound(f"There is no demo ticket {body.id}")
            return {"new": await runner.accept(self.tickets[body.id])}

        @app.post("/api/playground/answers", status_code=202)
        async def answer(body: DemoAnswer, runner: Desk, _: Reviewer) -> dict[str, bool]:
            """As the customer who sent the ticket, which only a playground lets a reviewer be."""
            sender = (await runner.known(body.id))["sender"]
            await runner.read_clock()
            day = runner.clock.now().date().isoformat()
            written = Answer(id=f"A-{uuid.uuid4().hex[:12]}", sender=sender, received_on=day, body=body.body)
            return {"new": await runner.answer(body.id, written)}

        @app.post("/api/playground/worker", status_code=202)
        async def worker(body: WorkerOrder, _: Reviewer) -> dict[str, str]:
            await asyncio.to_thread(self.start_worker, MOMENT if body.order == "kill_in_next_refund" else "")
            return {"worker": self.worker_state()}

        @app.post("/api/playground/clock", status_code=202)
        async def clock(body: Hours, runner: Desk, _: Reviewer) -> dict[str, float]:
            await runner.read_clock()
            offset = runner.clock.offset + timedelta(hours=body.hours)
            await runner.store.set_setting("clock_offset_seconds", str(offset.total_seconds()))
            return {"hours_ahead": offset.total_seconds() / 3600}


def run(home: Path, port: int, world_port: int) -> None:
    from billops.__main__ import load_tickets

    world_db, agent_db = home / "world.db", home / "billops.db"
    seed.build(world_db)
    for suffix in ("", "-wal", "-shm"):
        Path(f"{agent_db}{suffix}").unlink(missing_ok=True)
    world_url = f"http://127.0.0.1:{world_port}"
    os.environ.update(BILLOPS_DB=str(agent_db), WORLD_URL=world_url, BILLOPS_DEMO_CLOCK="1", BILLOPS_LEASE_SECONDS="4")
    os.environ["STRIPE_TEST_KEY"] = ""  # the playground plays with the stand-ins only

    async def serve(playground: Playground) -> None:
        async with open_runner() as runner:
            playground.start_worker()
            if runner.model_name == "offline-rules":
                print("Offline mode: a few keyword rules stand in for the model. See .env.example for a real one.")
            elif runner.model_name.endswith("ChatGPT plan"):
                print(f"{runner.model_name}: every ticket you send here counts against your plan.")
            print(f"Open http://127.0.0.1:{port}" + ("" if PAGE.is_dir() else " (the page is not built, see README)"))
            app = create_app(runner, playground)
            app.state.runner = runner
            await uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")).serve()

    def stop(*_: object) -> None:
        raise KeyboardInterrupt

    # The server passes SIGTERM on once it has shut down. Without this, that would end us before the children are stopped.
    signal.signal(signal.SIGTERM, stop)
    world = start_world(world_db, world_port)
    playground = Playground(dict(os.environ), world_url, load_tickets())
    try:
        asyncio.run(serve(playground))
    except KeyboardInterrupt:
        pass
    finally:
        playground.stop_worker()
        world.terminate()
        world.wait(10)

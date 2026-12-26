from __future__ import annotations

import asyncio
import os
import shutil
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from langchain_core.language_models import BaseChatModel

from billops.__main__ import load_tickets
from billops.clock import Clock
from billops.graph import Deps
from billops.offline import OfflineModel
from billops.policy import Policy
from billops.reviewers import Rota
from billops.runner import Runner, Ticket
from billops.store import open_store
from billops.tools import World
from mocks import seed
from mocks.app import create_app

POSTGRES = os.environ.get("BILLOPS_TEST_PG_DSN", "")
os.environ["STRIPE_TEST_KEY"] = ""  # whatever is in .env, no test talks to Stripe
REVIEWER, SECOND, THIRD = Rota.load().reviewers


class Bench:
    """The agent and the outside world, wired together in memory. Each `run` opens the agent anew from its database."""

    def __init__(self, home: Path, database: str):
        self.database = database
        self.app = create_app(str(home / "world.db"))
        self.model: BaseChatModel = OfflineModel()
        self.transport: httpx.AsyncBaseTransport = httpx.ASGITransport(self.app)
        self.rota = Rota.load()
        self.lease_seconds = 30.0
        self.clock = Clock()

    @asynccontextmanager
    async def open(self) -> AsyncIterator[Runner]:
        async with (
            httpx.AsyncClient(transport=self.transport, base_url="http://world") as client,
            open_store(self.database) as store,
        ):
            deps = Deps(self.model, World(client), Policy.load(), self.rota, retry_wait=0.001)
            yield Runner(deps, store, self.clock, self.lease_seconds)

    def run(self, work: Callable[[Runner], Awaitable[Any]]) -> Any:
        async def session() -> Any:
            async with self.open() as runner:
                return await work(runner)

        return asyncio.run(session())

    def submit(self, ticket: Ticket) -> str:
        return self.run(lambda runner: runner.submit(ticket))

    def status(self, ticket_id: str) -> str:
        return self.run(lambda runner: runner.status(ticket_id))

    def values(self, ticket_id: str) -> dict[str, Any]:
        return self.run(lambda runner: runner.snapshot(ticket_id)).values

    def answer(self, ticket_id: str, **fields: Any) -> str:
        """Hands in an answer and lets a worker act on it."""

        async def work(runner: Runner) -> str:
            snapshot = await runner.snapshot(ticket_id)
            waiting = await runner.status(ticket_id) == "waiting"
            proposal = snapshot.interrupts[0].value["proposal"] if waiting else "0" * 16
            await runner.decide(
                ticket_id, **{"verdict": "approve", "reviewer": REVIEWER, "proposal": proposal, **fields}
            )
            await runner.work_on_one(ticket_id)
            return await runner.status(ticket_id)

        return self.run(work)

    def ledger(self) -> dict[str, list[dict]]:
        async def read() -> dict:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(self.app), base_url="http://world") as client:
                return (await client.get("/ledger")).json()

        return asyncio.run(read())

    def refunds(self) -> list[tuple[str, int]]:
        return [(refund["charge_id"], refund["amount_cents"]) for refund in self.ledger()["refunds"]]


@pytest.fixture(scope="session")
def fresh_world(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("world") / "world.db"
    seed.build(path)
    return path


def make_postgres_database() -> tuple[str, Callable[[], None]]:
    import psycopg

    name = f"test_{uuid.uuid4().hex}"
    with psycopg.connect(POSTGRES, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {name}")

    def drop() -> None:
        with psycopg.connect(POSTGRES, autocommit=True) as admin:
            admin.execute(f"DROP DATABASE {name} WITH (FORCE)")

    return f"{POSTGRES.rsplit('/', 1)[0]}/{name}", drop


@pytest.fixture(params=["sqlite", "postgres"])
def bench(request: pytest.FixtureRequest, tmp_path: Path, fresh_world: Path) -> Bench:
    shutil.copy(fresh_world, tmp_path / "world.db")
    if request.param == "sqlite":
        return Bench(tmp_path, str(tmp_path / "billops.db"))
    if not POSTGRES:
        pytest.skip("BILLOPS_TEST_PG_DSN is not set")
    database, drop = make_postgres_database()
    request.addfinalizer(drop)
    return Bench(tmp_path, database)


@pytest.fixture(scope="session")
def tickets() -> dict[str, Ticket]:
    return {ticket.id: ticket for ticket in load_tickets()}

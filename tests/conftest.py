from __future__ import annotations

import asyncio
import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from langchain_core.language_models import BaseChatModel

from billops.__main__ import load_tickets
from billops.graph import ApprovalAnswer, Deps
from billops.offline import OfflineModel
from billops.policy import Policy
from billops.runner import Runner, Ticket
from billops.tools import World
from mocks import seed
from mocks.app import create_app

REVIEWER = "dana@quillmere.example"


class Bench:
    """The agent and the outside world, wired together in memory. Each `run` opens the agent anew from its database."""

    def __init__(self, home: Path):
        self.agent_db = home / "billops.db"
        self.app = create_app(str(home / "world.db"))
        self.model: BaseChatModel = OfflineModel()
        self.transport: httpx.AsyncBaseTransport = httpx.ASGITransport(self.app)

    def run(self, work: Callable[[Runner], Awaitable[Any]]) -> Any:
        async def session() -> Any:
            async with httpx.AsyncClient(transport=self.transport, base_url="http://world") as client:
                deps = Deps(model=self.model, world=World(client), policy=Policy.load(), retry_wait=0.001)
                async with Runner.open(self.agent_db, deps) as runner:
                    return await work(runner)

        return asyncio.run(session())

    def submit(self, ticket: Ticket) -> str:
        return self.run(lambda runner: runner.submit(ticket))

    def values(self, ticket_id: str) -> dict[str, Any]:
        return self.run(lambda runner: runner.snapshot(ticket_id)).values

    def answer(self, ticket_id: str, **fields: Any) -> str:
        async def work(runner: Runner) -> str:
            snapshot = await runner.snapshot(ticket_id)
            proposal = snapshot.interrupts[0].value["proposal"] if snapshot.interrupts else "0" * 16
            answer = {"verdict": "approve", "reviewer": REVIEWER, "proposal": proposal, **fields}
            return await runner.answer(ticket_id, ApprovalAnswer(**answer))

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


@pytest.fixture
def bench(tmp_path: Path, fresh_world: Path) -> Bench:
    shutil.copy(fresh_world, tmp_path / "world.db")
    return Bench(tmp_path)


@pytest.fixture(scope="session")
def tickets() -> dict[str, Ticket]:
    return {ticket.id: ticket for ticket in load_tickets()}

"""Starts, resumes and recovers tickets. One ticket is one LangGraph thread.

The `tickets` table only remembers which tickets were accepted. Where a ticket stands is read from its checkpoint and
nowhere else. The table is needed because a process that dies before the first checkpoint leaves no thread behind.
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

import aiosqlite
import httpx
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.types import Command, StateSnapshot
from pydantic import BaseModel, ConfigDict, Field

from billops.graph import ApprovalAnswer, Deps, approval_problem, build_graph
from billops.offline import OfflineModel
from billops.policy import Policy
from billops.tools import World

DEFAULT_WORLD_URL = "http://127.0.0.1:8261"
Status = Literal["new", "stopped", "waiting", "done"]


class Ticket(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[A-Za-z0-9-]{1,40}$")
    sender: str = Field(min_length=3, max_length=200)
    received_on: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    subject: str = Field(max_length=300)
    body: str = Field(max_length=10_000)


class NotAccepted(Exception):
    """The request is refused and nothing has changed."""


class Runner:
    def __init__(self, deps: Deps, connection: aiosqlite.Connection):
        # Nothing but a fixed list of harmless types is ever rebuilt from a checkpoint, whatever its bytes say.
        serde = JsonPlusSerializer(allowed_msgpack_modules=None)
        self._db = connection
        self.graph = build_graph(deps, AsyncSqliteSaver(connection, serde=serde))

    @classmethod
    @asynccontextmanager
    async def open(cls, database: str | Path, deps: Deps) -> AsyncIterator[Runner]:
        Path(database).parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(database, timeout=30) as connection:
            runner = cls(deps, connection)
            await runner.graph.checkpointer.setup()
            await connection.execute("CREATE TABLE IF NOT EXISTS tickets (id TEXT PRIMARY KEY, content TEXT NOT NULL)")
            await connection.commit()
            yield runner

    @staticmethod
    def _config(ticket_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": f"ticket:{ticket_id}"}}

    async def snapshot(self, ticket_id: str) -> StateSnapshot:
        return await self.graph.aget_state(self._config(ticket_id))

    async def status(self, ticket_id: str) -> Status:
        snapshot = await self.snapshot(ticket_id)
        if snapshot.created_at is None:
            return "new"
        if snapshot.interrupts:
            return "waiting"
        return "stopped" if snapshot.next else "done"

    async def ticket_ids(self) -> list[str]:
        async with self._db.execute("SELECT id FROM tickets ORDER BY rowid") as cursor:
            return [row[0] for row in await cursor.fetchall()]

    async def submit(self, ticket: Ticket) -> Status:
        """Safe to repeat: a ticket id is accepted once, and only with one content."""
        content = json.dumps(ticket.model_dump(), sort_keys=True)
        await self._db.execute("INSERT OR IGNORE INTO tickets VALUES (?, ?)", (ticket.id, content))
        await self._db.commit()
        if await self._content(ticket.id) != content:
            raise NotAccepted(f"Ticket {ticket.id} exists with a different content")
        return await self.advance(ticket.id)

    async def _content(self, ticket_id: str) -> str:
        async with self._db.execute("SELECT content FROM tickets WHERE id = ?", (ticket_id,)) as cursor:
            row = await cursor.fetchone()
        if row is None:
            raise NotAccepted(f"There is no ticket {ticket_id}")
        return row[0]

    async def advance(self, ticket_id: str) -> Status:
        """Runs a ticket until it is done or waits for a person, from wherever its last checkpoint is."""
        content = await self._content(ticket_id)
        status = await self.status(ticket_id)
        if status in ("new", "stopped"):
            start = {"ticket": json.loads(content)} if status == "new" else None
            await self.graph.ainvoke(start, self._config(ticket_id), durability="sync")
        return await self.status(ticket_id)

    async def recover(self) -> dict[str, Status]:
        """LangGraph keeps the checkpoints but restarts nothing by itself. This does, for every ticket left behind."""
        left = [
            ticket_id for ticket_id in await self.ticket_ids() if await self.status(ticket_id) in ("new", "stopped")
        ]
        return {ticket_id: await self.advance(ticket_id) for ticket_id in left}

    async def answer(self, ticket_id: str, answer: ApprovalAnswer) -> Status:
        """Resumes a waiting ticket. A finished ticket has to be refused here: LangGraph would accept a second resume
        without a word and return the old result."""
        await self._content(ticket_id)
        snapshot = await self.snapshot(ticket_id)
        if not snapshot.interrupts:
            raise NotAccepted(f"Ticket {ticket_id} is not waiting for an approval")
        problem = approval_problem(snapshot.values, answer)
        if problem:
            raise NotAccepted(problem)
        resume = Command(resume={snapshot.interrupts[0].id: answer.model_dump()})
        await self.graph.ainvoke(resume, self._config(ticket_id), durability="sync")
        return await self.status(ticket_id)


@asynccontextmanager
async def open_runner(database: str | Path | None = None, world_url: str | None = None) -> AsyncIterator[Runner]:
    """A runner set up from the environment."""
    provider = os.environ.get("LLM_PROVIDER", "offline")
    if provider != "offline":
        raise SystemExit(f"LLM_PROVIDER={provider} is not supported yet. Only the offline stand-in is.")
    url = world_url or os.environ.get("WORLD_URL", DEFAULT_WORLD_URL)
    async with httpx.AsyncClient(base_url=url, timeout=10) as client:
        deps = Deps(model=OfflineModel(), world=World(client), policy=Policy.load())
        async with Runner.open(database or os.environ.get("BILLOPS_DB", "var/billops.db"), deps) as runner:
            yield runner

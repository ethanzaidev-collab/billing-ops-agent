"""What the agent keeps besides the checkpoints: tickets and their queue, answers of reviewers, a log of events.

Works on SQLite and PostgreSQL. Every operation is a single statement, so each one happens completely or not at all, and
two processes that want the same thing are told apart by the database.

The queue says which ticket to look at. Where a ticket stands is known by its checkpoint alone; `summary` is a copy of
that for lists and counts, and nothing is ever decided from it.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, NamedTuple

import aiosqlite
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from billops import faults

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS tickets (
        id TEXT PRIMARY KEY, content TEXT NOT NULL, sender TEXT NOT NULL, accepted_at DOUBLE PRECISION NOT NULL,
        queue TEXT NOT NULL DEFAULT 'ready', signals INTEGER NOT NULL DEFAULT 0,
        failures INTEGER NOT NULL DEFAULT 0, last_error TEXT NOT NULL DEFAULT '',
        next_try_at DOUBLE PRECISION NOT NULL DEFAULT 0, due_at DOUBLE PRECISION,
        lease_token TEXT NOT NULL DEFAULT '', lease_until DOUBLE PRECISION NOT NULL DEFAULT 0,
        summary TEXT NOT NULL DEFAULT '{}')""",
    """CREATE TABLE IF NOT EXISTS answers (
        ticket_id TEXT NOT NULL, interrupt_id TEXT NOT NULL, content TEXT NOT NULL,
        applied INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (ticket_id, interrupt_id))""",
    """CREATE TABLE IF NOT EXISTS events (
        id TEXT PRIMARY KEY, at DOUBLE PRECISION NOT NULL, ticket_id TEXT NOT NULL, who TEXT NOT NULL,
        what TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS rehearsals (
        id TEXT PRIMARY KEY, ticket_id TEXT NOT NULL, at DOUBLE PRECISION NOT NULL, who TEXT NOT NULL,
        content TEXT NOT NULL)""",
    "CREATE TABLE IF NOT EXISTS access_tokens (hash TEXT PRIMARY KEY, person TEXT NOT NULL, role TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL)",
)
# Tickets at rest that need a look all the same: a deadline has passed, or an answer lies there whose sender died before
# announcing it.
PENDING = (
    "(queue = 'idle' AND (due_at <= ? OR EXISTS "
    "(SELECT 1 FROM answers WHERE answers.ticket_id = tickets.id AND applied = 0)))"
)
SETUP_LOCK = 826_026  # any number, as long as nothing else on the server uses it


class Claim(NamedTuple):
    ticket_id: str
    token: str
    signals: int


def _serializer() -> JsonPlusSerializer:
    # Nothing but a fixed list of harmless types is ever rebuilt from a checkpoint, whatever its bytes say.
    return JsonPlusSerializer(allowed_msgpack_modules=None)


class Store:
    checkpointer: BaseCheckpointSaver

    async def fetch(self, sql: str, args: Sequence[Any] = ()) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def compact(self) -> None:
        """Makes sure that deleted rows are gone from the file as well, where that is in our hands."""

    # Tickets ---------------------------------------------------------------------------------------------------------

    async def add_ticket(self, ticket_id: str, content: str, sender: str) -> bool:
        """True if the ticket is new."""
        added = await self.fetch(
            "INSERT INTO tickets (id, content, sender, accepted_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (id) DO NOTHING RETURNING id",
            (ticket_id, content, sender, time.time()),
        )
        return bool(added)

    async def ticket(self, ticket_id: str) -> dict[str, Any] | None:
        found = await self.fetch("SELECT * FROM tickets WHERE id = ?", (ticket_id,))
        return found[0] if found else None

    async def tickets(self) -> list[dict[str, Any]]:
        return await self.fetch("SELECT * FROM tickets ORDER BY accepted_at, id")

    async def busy(self, deadline_now: float) -> bool:
        """True if there is something to do, now or as soon as a lease or a pause is over."""
        return bool(
            await self.fetch(f"SELECT id FROM tickets WHERE queue = 'ready' OR {PENDING} LIMIT 1", (deadline_now,))
        )

    # Queue and leases ------------------------------------------------------------------------------------------------

    async def claim(self, lease_seconds: float, deadline_now: float, ticket_id: str | None = None) -> Claim | None:
        """Takes one ticket that needs a look. At most one caller gets it until the lease ends."""
        now, token = time.time(), uuid.uuid4().hex
        free = "lease_until <= ?"
        wanted = f"((queue = 'ready' AND next_try_at <= ?) OR {PENDING})"
        only = "AND id = ?" if ticket_id else ""
        taken = await self.fetch(
            f"UPDATE tickets SET lease_token = ?, lease_until = ? WHERE {free} AND id = ("
            f"SELECT id FROM tickets WHERE {free} AND {wanted} {only} ORDER BY accepted_at, id LIMIT 1) "
            "RETURNING id, signals",
            (token, now + lease_seconds, now, now, now, deadline_now, *([ticket_id] if ticket_id else [])),
        )
        return Claim(taken[0]["id"], token, taken[0]["signals"]) if taken else None

    async def claim_to_erase(self, ticket_id: str, lease_seconds: float) -> Claim | None:
        """Takes a ticket out of the queue for good. Should we die now, no worker starts it again from nothing."""
        now, token = time.time(), uuid.uuid4().hex
        taken = await self.fetch(
            "UPDATE tickets SET queue = 'erasing', lease_token = ?, lease_until = ? "
            "WHERE id = ? AND lease_until <= ? RETURNING id, signals",
            (token, now + lease_seconds, ticket_id, now),
        )
        return Claim(taken[0]["id"], token, taken[0]["signals"]) if taken else None

    async def renew(self, claim: Claim, lease_seconds: float) -> bool:
        """False if somebody else has the ticket by now."""
        now = time.time()
        kept = await self.fetch(
            "UPDATE tickets SET lease_until = ? WHERE id = ? AND lease_token = ? RETURNING id",
            (now + lease_seconds, claim.ticket_id, claim.token),
        )
        return bool(kept)

    async def release(self, claim: Claim, summary: dict[str, Any], due_at: float | None) -> bool:
        """Puts the ticket down. If something was signalled while it was being worked on, it is looked at again."""
        done = await self.fetch(
            "UPDATE tickets SET queue = CASE WHEN signals = ? THEN 'idle' ELSE 'ready' END, summary = ?, due_at = ?, "
            "failures = 0, last_error = '', next_try_at = 0, lease_token = '', lease_until = 0 "
            "WHERE id = ? AND lease_token = ? RETURNING id",
            (claim.signals, json.dumps(summary), due_at, claim.ticket_id, claim.token),
        )
        return bool(done)

    async def give_up(self, claim: Claim, error: str, retry_in: float | None) -> bool:
        """After an error: another try later, or, without `retry_in`, onto the list of failed tickets."""
        done = await self.fetch(
            "UPDATE tickets SET queue = ?, failures = failures + 1, last_error = ?, next_try_at = ?, "
            "lease_token = '', lease_until = 0 WHERE id = ? AND lease_token = ? RETURNING id",
            (
                "failed" if retry_in is None else "ready",
                error[:300],
                time.time() + (retry_in or 0),
                claim.ticket_id,
                claim.token,
            ),
        )
        return bool(done)

    async def signal(self, ticket_id: str) -> None:
        await self.fetch(
            "UPDATE tickets SET signals = signals + 1, queue = 'ready', next_try_at = 0 "
            "WHERE id = ? AND queue <> 'erasing' RETURNING id",
            (ticket_id,),
        )

    async def revive(self, ticket_id: str) -> bool:
        """Takes a ticket off the list of failed ones. True for one caller only."""
        done = await self.fetch(
            "UPDATE tickets SET signals = signals + 1, queue = 'ready', failures = 0, next_try_at = 0 "
            "WHERE id = ? AND queue = 'failed' RETURNING id",
            (ticket_id,),
        )
        return bool(done)

    # Answers ---------------------------------------------------------------------------------------------------------

    async def put_answer(self, ticket_id: str, interrupt_id: str, answer: dict[str, Any]) -> bool:
        """The first answer to a question counts. False for every later one."""
        first = await self.fetch(
            "INSERT INTO answers (ticket_id, interrupt_id, content) VALUES (?, ?, ?) ON CONFLICT (ticket_id, interrupt_id) DO NOTHING RETURNING ticket_id",
            (ticket_id, interrupt_id, json.dumps(answer)),
        )
        return bool(first)

    async def answer(self, ticket_id: str, interrupt_id: str) -> dict[str, Any] | None:
        found = await self.fetch(
            "SELECT content FROM answers WHERE ticket_id = ? AND interrupt_id = ?", (ticket_id, interrupt_id)
        )
        return json.loads(found[0]["content"]) if found else None

    async def settle_answers(self, ticket_id: str, open_question: str) -> None:
        """Every answer but one to the question that is open now has done its work."""
        await self.fetch(
            "UPDATE answers SET applied = 1 WHERE ticket_id = ? AND interrupt_id <> ? AND applied = 0 RETURNING ticket_id",
            (ticket_id, open_question),
        )

    # Events, rehearsals, people, settings ----------------------------------------------------------------------------

    async def log(self, ticket_id: str, who: str, what: str) -> None:
        await self.fetch(
            "INSERT INTO events VALUES (?, ?, ?, ?, ?) RETURNING id",
            (uuid.uuid4().hex, time.time(), ticket_id, who, what),
        )

    async def events(self, ticket_id: str) -> list[dict[str, Any]]:
        return await self.fetch("SELECT at, who, what FROM events WHERE ticket_id = ? ORDER BY at, id", (ticket_id,))

    async def put_rehearsal(self, rehearsal_id: str, ticket_id: str, who: str, content: dict[str, Any]) -> None:
        await self.fetch(
            "INSERT INTO rehearsals VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (id) DO UPDATE SET content = excluded.content RETURNING id",
            (rehearsal_id, ticket_id, time.time(), who, json.dumps(content)),
        )

    async def rehearsals(self, ticket_id: str) -> list[dict[str, Any]]:
        rows = await self.fetch("SELECT * FROM rehearsals WHERE ticket_id = ? ORDER BY at, id", (ticket_id,))
        return [{**row, "content": json.loads(row["content"])} for row in rows]

    async def add_token(self, hashed: str, person: str, role: str) -> None:
        await self.fetch("INSERT INTO access_tokens VALUES (?, ?, ?) RETURNING hash", (hashed, person, role))

    async def revoke_tokens(self, person: str) -> int:
        return len(await self.fetch("DELETE FROM access_tokens WHERE person = ? RETURNING hash", (person,)))

    async def person(self, hashed: str) -> dict[str, Any] | None:
        found = await self.fetch("SELECT person, role FROM access_tokens WHERE hash = ?", (hashed,))
        return found[0] if found else None

    async def setting(self, name: str, default: str) -> str:
        found = await self.fetch("SELECT value FROM settings WHERE name = ?", (name,))
        return found[0]["value"] if found else default

    async def set_setting(self, name: str, value: str) -> None:
        await self.fetch(
            "INSERT INTO settings VALUES (?, ?) ON CONFLICT (name) DO UPDATE SET value = excluded.value RETURNING name",
            (name, value),
        )

    async def erase(self, claim: Claim) -> None:
        """Everything about one ticket: rows, checkpoints and the threads of its rehearsals. The caller holds it."""
        for rehearsal in await self.rehearsals(claim.ticket_id):
            await self.checkpointer.adelete_thread(rehearsal_thread(rehearsal["id"]))
        await self.checkpointer.adelete_thread(ticket_thread(claim.ticket_id))
        for table in ("answers", "events", "rehearsals"):
            await self.fetch(f"DELETE FROM {table} WHERE ticket_id = ? RETURNING ticket_id", (claim.ticket_id,))
        # Last, so that a crash on the way leaves a ticket that can be erased again.
        await self.fetch(
            "DELETE FROM tickets WHERE id = ? AND lease_token = ? RETURNING id", (claim.ticket_id, claim.token)
        )


def ticket_thread(ticket_id: str) -> str:
    return f"ticket:{ticket_id}"


def rehearsal_thread(rehearsal_id: str) -> str:
    return f"rehearsal:{rehearsal_id}"


class _FaultPoints:
    """Saving is a moment to be killed at as well, before and after."""

    async def aput(self, *args: Any, **kwargs: Any) -> Any:
        faults.point("checkpoint about to be saved")
        saved = await super().aput(*args, **kwargs)  # type: ignore[misc]
        faults.point("checkpoint saved")
        return saved

    async def aput_writes(self, *args: Any, **kwargs: Any) -> None:
        faults.point("writes of a node about to be saved")
        await super().aput_writes(*args, **kwargs)  # type: ignore[misc]
        faults.point("writes of a node saved")


class SqliteStore(Store):
    def __init__(self, connection: aiosqlite.Connection, checkpoints: aiosqlite.Connection):
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        self._db = connection
        saver = type("Saver", (_FaultPoints, AsyncSqliteSaver), {})
        self.checkpointer = saver(checkpoints, serde=_serializer())

    async def fetch(self, sql: str, args: Sequence[Any] = ()) -> list[dict[str, Any]]:
        return [dict(row) for row in await self._db.execute_fetchall(sql, args)]

    async def compact(self) -> None:
        await self._db.execute("VACUUM")
        await self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")


class PostgresStore(Store):
    def __init__(self, pool: Any):
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

        self._pool = pool
        saver = type("Saver", (_FaultPoints, AsyncPostgresSaver), {})
        self.checkpointer = saver(pool, serde=_serializer())

    async def fetch(self, sql: str, args: Sequence[Any] = ()) -> list[dict[str, Any]]:
        async with self._pool.connection() as connection:
            cursor = await connection.execute(sql.replace("?", "%s"), args)
            return await cursor.fetchall() if cursor.description else []


@asynccontextmanager
async def open_store(database: str) -> AsyncIterator[Store]:
    if database.startswith(("postgresql://", "postgres://")):
        from psycopg.rows import dict_row
        from psycopg_pool import AsyncConnectionPool

        options = {"autocommit": True, "row_factory": dict_row, "prepare_threshold": 0}
        async with AsyncConnectionPool(database, min_size=1, max_size=8, kwargs=options, open=False) as pool:
            store: Store = PostgresStore(pool)
            async with pool.connection() as guard:  # processes that start together must not create tables together
                await guard.execute("SELECT pg_advisory_lock(%s)", (SETUP_LOCK,))
                try:
                    for statement in SCHEMA:
                        await store.fetch(statement)
                    await store.checkpointer.setup()
                finally:
                    await guard.execute("SELECT pg_advisory_unlock(%s)", (SETUP_LOCK,))
            yield store
        return

    Path(database).parent.mkdir(parents=True, exist_ok=True)
    async with (
        aiosqlite.connect(database, timeout=30, isolation_level=None) as connection,
        # The checkpointer opens transactions on its connection, so it gets one of its own.
        aiosqlite.connect(database, timeout=30) as checkpoints,
    ):
        connection.row_factory = aiosqlite.Row
        for each in (connection, checkpoints):
            await each.execute("PRAGMA secure_delete = ON")
        await connection.execute("PRAGMA journal_mode = WAL")
        store = SqliteStore(connection, checkpoints)
        for statement in SCHEMA:
            await store.fetch(statement)
        await store.checkpointer.setup()
        yield store

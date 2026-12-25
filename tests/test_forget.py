"""After `forget`, nothing of the customer may be left in the database: not in a table, not in a leftover page of the file."""

import asyncio
from pathlib import Path

import pytest

from billops.rehearsal import PolicyChanges, checkpoint_id, history, rehearse
from billops.runner import Answer, NotAccepted, Ticket
from tests.conftest import REVIEWER

# Things that belong to the customer of T-1002 and to nobody else.
TRACES = (
    "nora.hale",
    "Nora Hale",
    "Hi Nora",
    "cus_0002",
    "sub_0002",
    "ch_1004",
    "inv_1003",
    "Business plan ten days ago",
)


def everything_in(bench) -> bytes:
    if not bench.database.startswith("postgresql"):
        return b"".join(
            Path(f"{bench.database}{end}").read_bytes()
            for end in ("", "-wal")
            if Path(f"{bench.database}{end}").exists()
        )

    async def read(runner) -> bytes:
        tables = await runner.store.fetch("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        found = b""
        for table in tables:
            for row in await runner.store.fetch(f"SELECT * FROM {table['tablename']}"):
                found += b" ".join(v if isinstance(v, bytes) else str(v).encode() for v in row.values())
        return found

    return bench.run(read)


def test_nothing_is_left(bench, tickets):
    bench.submit(tickets["T-1001"])
    bench.submit(tickets["T-1002"])
    with pytest.raises(NotAccepted):
        bench.answer("T-1002", amount_cents=10**9)
    bench.answer("T-1002", note="Nora Hale called about this")
    second = Ticket(**{**tickets["T-1002"].model_dump(), "id": "T-2002", "sender": "Nora.Hale@customer02.example"})
    bench.submit(second)
    third = Ticket(**{**tickets["T-1008"].model_dump(), "id": "T-2003", "sender": tickets["T-1002"].sender})
    bench.submit(third.model_copy(update={"body": "Please change my plan."}))

    async def answer_it(runner):
        written = Answer(id="A-1", sender=third.sender, received_on="2026-12-16", body="Nora Hale here: Solo, please.")
        await runner.answer("T-2003", written)
        await runner.drain()

    bench.run(answer_it)

    async def rehearse_it(runner):
        start = next(s for s in await history(runner, "T-1002") if s.next == ("apply_policy",))
        await rehearse(runner, "T-1002", checkpoint_id(start), PolicyChanges(), REVIEWER, "approve")

    bench.run(rehearse_it)
    before = everything_in(bench)
    assert all(trace.encode() in before for trace in TRACES)

    assert bench.run(lambda runner: runner.forget("NORA.HALE@customer02.example")) == 3

    after = everything_in(bench)
    assert [trace for trace in TRACES if trace.encode() in after] == []
    assert bench.values("T-1001")["situation"] == "refunded"  # the others are untouched
    assert b"ada.lund" in after


def test_a_ticket_in_the_hands_of_a_worker_is_waited_for(bench, tickets):
    async def go(runner):
        await runner.accept(tickets["T-1001"])
        claim = await runner._claim()
        with pytest.raises(NotAccepted, match="being worked on"):
            await runner.forget(tickets["T-1001"].sender, patience=0.2)
        erasing = asyncio.create_task(runner.forget(tickets["T-1001"].sender))
        await asyncio.sleep(0.1)
        await runner.store.release(claim, {}, None)
        assert await erasing == 1
        assert await runner.store.tickets() == []

    bench.run(go)


def test_a_ticket_half_erased_is_not_started_again(bench, tickets):
    """Died after the checkpoints were gone and before the ticket was. A worker must not see a brand-new ticket."""
    bench.submit(tickets["T-1001"])

    async def go(runner):
        runner.lease_seconds = 0
        claim = await runner.store.claim_to_erase("T-1001", 0)
        await runner.store.checkpointer.adelete_thread("ticket:T-1001")
        await runner.store.signal("T-1001")
        assert claim is not None
        assert await runner.drain() == 0
        assert await runner.forget(tickets["T-1001"].sender) == 1

    bench.run(go)
    assert len(bench.ledger()["requests"]) == 2

"""Several workers, one database: nobody works on the same ticket at the same time, and nothing gets lost."""

import asyncio
from contextlib import AsyncExitStack

import httpx
import pytest

from billops.runner import NotAccepted, Runner


async def open_many(bench, stack: AsyncExitStack, count: int) -> list[Runner]:
    """Independent runners, each with connections of its own, like separate processes."""
    return [await stack.enter_async_context(bench.open()) for _ in range(count)]


def test_one_ticket_goes_to_one_of_many(bench, tickets):
    async def go() -> None:
        async with AsyncExitStack() as stack:
            runners = await open_many(bench, stack, 8)
            await runners[0].accept(tickets["T-1001"])
            claims = await asyncio.gather(*[runner._claim() for runner in runners for _ in range(4)])
            assert sum(claim is not None for claim in claims) == 1

    asyncio.run(go())


def test_many_workers_do_everything_exactly_once(bench, tickets):
    async def go() -> None:
        async with AsyncExitStack() as stack:
            runners = await open_many(bench, stack, 4)
            for ticket in tickets.values():
                await runners[0].accept(ticket)
            await asyncio.gather(*[runner.drain() for runner in runners])
            statuses = {name: await runners[0].status(name) for name in tickets}
            still_open = {"T-1002": "waiting", "T-1005": "waiting", "T-1006": "asked", "T-1008": "asked"}
            assert statuses == {name: still_open.get(name, "done") for name in tickets}

    asyncio.run(go())
    ledger = bench.ledger()
    assert len(ledger["refunds"]) == 2
    assert len(ledger["mail"]) == 6
    # Not merely no double effect: with leases there is not even a repeated request.
    assert {request["answer"] for request in ledger["requests"]} == {"new"}


class Gate(httpx.AsyncBaseTransport):
    """Holds the first refund request until the test lets it go."""

    def __init__(self, inner: httpx.AsyncBaseTransport):
        self.inner = inner
        self.reached, self.open = asyncio.Event(), asyncio.Event()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/refunds" and not self.reached.is_set():
            self.reached.set()
            await self.open.wait()
        return await self.inner.handle_async_request(request)


def test_a_worker_that_lost_its_lease_stops(bench, tickets):
    """The first worker hangs, its lease is taken away, a second one finishes. The first must not write anything after."""
    bench.lease_seconds = 0.3

    async def go() -> None:
        plain = bench.transport
        async with AsyncExitStack() as stack:
            bench.transport = gate = Gate(plain)
            [slow] = await open_many(bench, stack, 1)
            bench.transport = plain
            [quick] = await open_many(bench, stack, 1)
            await slow.accept(tickets["T-1001"])
            hanging = asyncio.create_task(slow.work_on_one())
            await gate.reached.wait()
            # What a long pause of the process or a cut network looks like to the others.
            await slow.store.fetch("UPDATE tickets SET lease_until = 0 WHERE id = 'T-1001' RETURNING id")
            assert await quick.work_on_one("T-1001")
            assert await asyncio.wait_for(hanging, 5)
            assert not gate.open.is_set()  # it was stopped where it hung
            row = await quick.store.ticket("T-1001")
            assert (row["queue"], row["failures"], row["last_error"]) == ("idle", 0, "")
            steps = [step["node"] for step in (await quick.snapshot("T-1001")).values["steps"]]
            assert len(steps) == len(set(steps)) == 9

    asyncio.run(go())
    assert bench.refunds() == [("ch_1003", 4900)]


def test_a_long_step_keeps_its_lease(bench, tickets):
    bench.lease_seconds = 0.3

    async def go() -> None:
        async with AsyncExitStack() as stack:
            bench.transport = gate = Gate(bench.transport)
            slow, other = await open_many(bench, stack, 2)
            await slow.accept(tickets["T-1001"])
            working = asyncio.create_task(slow.work_on_one())
            await gate.reached.wait()
            await asyncio.sleep(0.8)  # well past the length of one lease
            assert await other.work_on_one() is False
            gate.open.set()
            assert await working

    asyncio.run(go())
    assert bench.status("T-1001") == "done"


def test_a_signal_during_the_work_is_not_lost(bench, tickets):
    async def go(runner: Runner) -> None:
        await runner.accept(tickets["T-1002"])
        claim = await runner._claim()
        await runner.store.signal("T-1002")
        await runner.store.release(claim, {}, None)
        assert (await runner.store.ticket("T-1002"))["queue"] == "ready"

    bench.run(go)


def test_a_bug_costs_one_ticket_and_not_the_worker(bench, tickets):
    class Broken(httpx.AsyncBaseTransport):
        def __init__(self, inner):
            self.inner = inner

        async def handle_async_request(self, request):
            if "cus_0001" in str(request.url):
                raise ZeroDivisionError("a bug")
            return await self.inner.handle_async_request(request)

    bench.transport = Broken(bench.transport)

    async def go(runner: Runner) -> None:
        for name in ("T-1001", "T-1003"):
            await runner.accept(tickets[name])
        await runner.drain()

    bench.run(go)
    assert bench.run(lambda runner: runner.store.ticket("T-1001"))["last_error"] == "ZeroDivisionError: a bug"
    assert bench.status("T-1003") == "done"


def test_only_failed_tickets_can_be_retried(bench, tickets):
    bench.submit(tickets["T-1001"])
    for name in ("T-1001", "T-9999"):
        with pytest.raises(NotAccepted):
            bench.run(lambda runner, name=name: runner.retry(name, "dana@quillmere.example"))


def test_the_worker_stops_when_asked(bench, tickets):
    async def go(runner: Runner) -> None:
        stop = asyncio.Event()
        worker = asyncio.create_task(runner.work(stop, idle_wait=0.02))
        await runner.accept(tickets["T-1001"])
        for _ in range(500):
            if await runner.status("T-1001") == "done":
                break
            await asyncio.sleep(0.01)
        stop.set()
        await asyncio.wait_for(worker, 5)

    bench.run(go)
    assert bench.status("T-1001") == "done"


def test_a_late_worker_cannot_put_down_what_another_one_holds(bench, tickets):
    async def go(runner: Runner) -> None:
        await runner.accept(tickets["T-1001"])
        late = await runner._claim()
        await runner.store.fetch("UPDATE tickets SET lease_until = 0 WHERE id = 'T-1001' RETURNING id")
        current = await runner._claim()
        assert not await runner.store.renew(late, 30)
        assert not await runner.store.release(late, {"status": "wrong"}, None)
        assert not await runner.store.give_up(late, "wrong", None)
        row = await runner.store.ticket("T-1001")
        assert (row["lease_token"], row["queue"], row["summary"]) == (current.token, "ready", "{}")

    bench.run(go)

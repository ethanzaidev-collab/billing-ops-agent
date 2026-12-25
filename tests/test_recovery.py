"""Real processes, really killed, at the worst moments. `evals/faults.py` visits all the others."""

import os
import socket
import subprocess
import sys

import httpx
import pytest

from billops import faults
from billops.demo import start_world


def free_port() -> int:
    with socket.socket() as probe:
        for port in range(8266, 8270):
            try:
                probe.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    pytest.fail("No free port between 8266 and 8269")


@pytest.mark.parametrize(
    ("place", "refund_requests", "mail_requests"),
    [
        ("execute: POST /refunds about to be sent", 1, 1),
        ("execute: POST /refunds answered", 2, 1),
        ("send_reply: POST /mail about to be sent", 1, 1),
        ("send_reply: POST /mail answered", 1, 2),
        # Found by evals/faults.py: LangGraph then reports nothing as `next`, and the ticket was taken for finished.
        ("writes of a node saved#5", 1, 1),
        ("writes of a node saved#9", 1, 1),
    ],
)
def test_killed_worker_loses_nothing_and_repeats_nothing(bench, tmp_path, place, refund_requests, mail_requests):
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    env = {**os.environ, "BILLOPS_DB": bench.database, "WORLD_URL": url, "BILLOPS_LEASE_SECONDS": "1"}
    env["LLM_PROVIDER"] = "offline"
    command = [sys.executable, "-m", "billops"]
    world = start_world(tmp_path / "world.db", port)
    try:
        killed = subprocess.run([*command, "run", "--only", "T-1001"], env={**env, "BILLOPS_CRASH_AT": place})
        assert killed.returncode == faults.EXIT_CODE
        subprocess.run([*command, "work", "--until-idle"], env=env, check=True)
        ledger = httpx.get(f"{url}/ledger").json()
    finally:
        world.terminate()
        world.wait(10)

    assert [(r["charge_id"], r["amount_cents"]) for r in ledger["refunds"]] == [("ch_1003", 4900)]
    assert len(ledger["mail"]) == 1
    # The repeated request is real; it is the key that keeps it from becoming a second refund.
    kinds = [request["kind"] for request in ledger["requests"]]
    assert (kinds.count("refund"), kinds.count("mail")) == (refund_requests, mail_requests)
    steps = [step["node"] for step in bench.values("T-1001")["steps"]]
    assert steps == [
        "read_ticket",
        "identify_customer",
        "look_up_billing",
        "apply_policy",
        "recheck",
        "execute",
        "draft_reply",
        "send_reply",
        "close",
    ]


def test_ticket_accepted_but_never_started_is_picked_up(bench, tickets):
    """The process died after the ticket was stored and before LangGraph wrote its first checkpoint."""
    bench.run(lambda runner: runner.accept(tickets["T-1001"]))
    assert bench.status("T-1001") == "new"
    bench.run(lambda runner: runner.drain())
    assert bench.status("T-1001") == "done"
    assert bench.refunds() == [("ch_1003", 4900)]


def test_workers_leave_waiting_tickets_alone(bench, tickets):
    bench.submit(tickets["T-1002"])
    assert bench.run(lambda runner: runner.drain()) == 0
    assert bench.refunds() == []


class LostAnswers(httpx.AsyncBaseTransport):
    """Delivers every request, then loses the answer to the first few that change something."""

    def __init__(self, inner: httpx.AsyncBaseTransport, losses: int):
        self.inner, self.losses = inner, losses

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self.inner.handle_async_request(request)
        if request.method == "POST" and self.losses:
            self.losses -= 1
            raise httpx.ReadTimeout("lost", request=request)
        return response


def test_lost_answer_is_retried_with_the_same_key(bench, tickets):
    bench.transport = LostAnswers(bench.transport, losses=2)
    assert bench.submit(tickets["T-1001"]) == "done"
    assert bench.refunds() == [("ch_1003", 4900)]


def test_provider_down_for_long_ends_on_the_list_and_can_go_on(bench, tickets):
    working = bench.transport
    bench.transport = LostAnswers(working, losses=999)
    bench.run(lambda runner: runner.accept(tickets["T-1001"]))
    bench.run(lambda runner: runner.drain())
    row = bench.run(lambda runner: runner.store.ticket("T-1001"))
    assert (row["queue"], row["failures"]) == ("failed", 5)
    assert "ReadTimeout" in row["last_error"]
    # The provider took the refund at the first attempt; none of the answers came back.
    assert bench.refunds() == [("ch_1003", 4900)]

    bench.transport = working

    async def another_try(runner):
        await runner.retry("T-1001", "dana@quillmere.example")
        await runner.drain()

    bench.run(another_try)
    assert bench.status("T-1001") == "done"
    assert bench.refunds() == [("ch_1003", 4900)]
    assert len(bench.ledger()["mail"]) == 1


def test_address_changed_between_the_reply_and_its_checkpoint(bench, tmp_path, tickets):
    """The reply was sent, the worker died, and the customer has another address when the next worker comes."""
    import sqlite3

    class DiesAfterMail(httpx.AsyncBaseTransport):
        def __init__(self, inner):
            self.inner = inner

        async def handle_async_request(self, request):
            answer = await self.inner.handle_async_request(request)
            if request.url.path == "/mail":
                raise ZeroDivisionError("gone")
            return answer

    working = bench.transport
    bench.transport = DiesAfterMail(working)
    bench.submit(tickets["T-1001"])
    with sqlite3.connect(tmp_path / "world.db") as world:
        world.execute("UPDATE customers SET email = 'ada@new.example' WHERE id = 'cus_0001'")
    bench.transport = working

    async def another_try(runner):
        await runner.retry("T-1001", "dana@quillmere.example")
        await runner.drain()

    bench.run(another_try)
    assert bench.status("T-1001") == "done"
    [mail] = bench.ledger()["mail"]
    assert mail["recipient"] == tickets["T-1001"].sender


def test_an_answer_whose_sender_died_is_found(bench, tickets):
    bench.submit(tickets["T-1002"])

    async def store_and_die(runner):
        question = (await runner.snapshot("T-1002")).interrupts[0]
        answer = {"verdict": "approve", "reviewer": "dana@quillmere.example", "proposal": question.value["proposal"]}
        assert await runner.store.put_answer("T-1002", question.id, answer)

    bench.run(store_and_die)
    bench.run(lambda runner: runner.drain())
    assert bench.status("T-1002") == "done"
    assert bench.run(lambda runner: runner.drain()) == 0  # and it is not looked at for ever

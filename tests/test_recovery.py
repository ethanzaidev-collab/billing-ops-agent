"""Real processes, really killed. The full grid of places comes with the fault injection matrix; these are the worst four."""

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
        for port in range(8265, 8270):
            try:
                probe.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    pytest.fail("No free port between 8265 and 8269")


@pytest.mark.parametrize(
    ("place", "refund_requests", "mail_requests"),
    [
        ("execute.before_call", 1, 1),
        ("execute.after_call", 2, 1),
        ("send_reply.before_call", 1, 1),
        ("send_reply.after_call", 1, 2),
    ],
)
def test_killed_worker_loses_nothing_and_repeats_nothing(bench, tmp_path, place, refund_requests, mail_requests):
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    env = {**os.environ, "BILLOPS_DB": str(bench.agent_db), "WORLD_URL": url}
    command = [sys.executable, "-m", "billops"]
    world = start_world(tmp_path / "world.db", port)
    try:
        killed = subprocess.run([*command, "run", "--only", "T-1001"], env={**env, "BILLOPS_CRASH_AT": place})
        assert killed.returncode == faults.EXIT_CODE
        subprocess.run([*command, "recover"], env=env, check=True)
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
    ticket = tickets["T-1001"]

    async def only_store(runner):
        import json

        content = json.dumps(ticket.model_dump(), sort_keys=True)
        await runner._db.execute("INSERT INTO tickets VALUES (?, ?)", (ticket.id, content))
        await runner._db.commit()

    bench.run(only_store)
    assert bench.run(lambda runner: runner.recover()) == {"T-1001": "done"}
    assert bench.refunds() == [("ch_1003", 4900)]


def test_recovery_leaves_waiting_tickets_alone(bench, tickets):
    bench.submit(tickets["T-1002"])
    assert bench.run(lambda runner: runner.recover()) == {}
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


def test_after_the_last_retry_the_ticket_is_kept_and_can_go_on(bench, tickets):
    from billops.tools import ProviderUnavailable

    working = bench.transport
    bench.transport = LostAnswers(working, losses=99)
    with pytest.raises(ProviderUnavailable):
        bench.submit(tickets["T-1001"])
    assert bench.run(lambda runner: runner.status("T-1001")) == "stopped"
    bench.transport = working
    assert bench.run(lambda runner: runner.recover()) == {"T-1001": "done"}
    assert bench.refunds() == [("ch_1003", 4900)]

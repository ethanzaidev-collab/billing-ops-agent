"""The HTTP interface, first by walking over every route it has."""

import re

import httpx
import pytest
from fastapi.routing import APIRoute

from billops.api import create_app
from tests.conftest import REVIEWER, SECOND


def visit(bench, scenario):
    """Runs `scenario(client, runner, tokens)` against the interface in memory."""

    async def go(runner):
        app = create_app(runner)
        app.state.runner = runner
        tokens = {
            "dana": await runner.issue_token(REVIEWER),
            "omar": await runner.issue_token(SECOND),
            "intake": await runner.issue_token("mail-gateway", "intake"),
        }
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://desk") as client:
            return await scenario(
                client, runner, {name: {"Authorization": f"Bearer {t}"} for name, t in tokens.items()}
            )

    return bench.run(go)


ROUTES = sorted(
    (method, route.path)
    for route in create_app().routes
    if isinstance(route, APIRoute) and route.path != "/api/health"
    for method in route.methods
)


def test_the_walk_covers_the_interface():
    assert len(ROUTES) == 11


@pytest.mark.parametrize(("method", "path"), ROUTES)
def test_every_route_wants_the_right_token(bench, method, path):
    address = re.sub(r"\{\w+\}", "T-1001", path)
    right = "intake" if (method, path) == ("POST", "/api/tickets") else "dana"
    wrong = "dana" if right == "intake" else "intake"

    async def scenario(client, runner, tokens):
        assert (await client.request(method, address)).status_code == 401
        for header in ("Bearer", "Bearer ", "Bearer bo_guess", "Basic ZGFuYTp4"):
            answer = await client.request(method, address, headers={"Authorization": header})
            assert answer.status_code == 401
        assert (await client.request(method, address, headers=tokens[wrong])).status_code == 403
        assert (await client.request(method, address, headers=tokens[right])).status_code not in (401, 403, 500)
        assert await runner.store.tickets() == []

    visit(bench, scenario)


def test_from_ticket_to_refund_over_http(bench, tickets):
    async def scenario(client, runner, tokens):
        sent = await client.post("/api/tickets", json=tickets["T-1002"].model_dump(), headers=tokens["intake"])
        assert (sent.status_code, sent.json()) == (202, {"id": "T-1002", "new": True})
        again = await client.post("/api/tickets", json=tickets["T-1002"].model_dump(), headers=tokens["intake"])
        assert again.json()["new"] is False
        [row] = (await client.get("/api/tickets", headers=tokens["dana"])).json()
        assert row["status"] == "queued"

        await runner.drain()
        [mine] = (await client.get("/api/approvals", headers=tokens["dana"])).json()
        assert (mine["ticket_id"], mine["amount_cents"]) == ("T-1002", 199_000)
        assert (await client.get("/api/approvals", headers=tokens["omar"])).json() == []

        body = {"verdict": "approve", "proposal": mine["proposal"], "amount_cents": 150_000}
        address = "/api/tickets/T-1002/decision"
        assert (await client.post(address, json=body, headers=tokens["omar"])).status_code == 409
        assert (await client.post(address, json=body, headers=tokens["dana"])).status_code == 202
        assert (await client.post(address, json=body, headers=tokens["dana"])).status_code == 409
        between = (await client.get("/api/tickets/T-1002", headers=tokens["dana"])).json()
        assert (between["status"], between["approval"]) == ("queued", None)

        await runner.drain()
        assert (await client.post(address, json=body, headers=tokens["dana"])).status_code == 409
        full = (await client.get("/api/tickets/T-1002", headers=tokens["dana"])).json()
        assert (full["status"], full["refunded_cents"]) == ("done", 150_000)
        assert [event["who"] for event in full["events"]] == [SECOND, REVIEWER]
        stats = (await client.get("/api/stats", headers=tokens["dana"])).json()
        assert (stats["by_status"], stats["refunded_cents"], stats["cost_microusd"]) == ({"done": 1}, 150_000, 0)

    visit(bench, scenario)
    assert bench.refunds() == [("ch_1004", 150_000)]


@pytest.mark.parametrize(
    "extra",
    [{"reviewer": SECOND}, {"verdict": "pass_on"}, {"amount_cents": 0}, {"amount_cents": 1.5}, {"proposal": ""}],
)
def test_a_request_cannot_say_more_than_it_may(bench, tickets, extra):
    async def scenario(client, runner, tokens):
        await runner.submit(tickets["T-1002"])
        proposal = (await runner.snapshot("T-1002")).interrupts[0].value["proposal"]
        body = {"verdict": "approve", "proposal": proposal, **extra}
        answer = await client.post("/api/tickets/T-1002/decision", json=body, headers=tokens["dana"])
        assert answer.status_code == 422
        await runner.drain()
        assert await runner.status("T-1002") == "waiting"

    visit(bench, scenario)


def test_checkpoints_and_a_rehearsal_over_http(bench, tickets):
    async def scenario(client, runner, tokens):
        await runner.submit(tickets["T-1004"])
        points = (await client.get("/api/tickets/T-1004/checkpoints", headers=tokens["dana"])).json()
        assert [point["next"] for point in points][-1] == []
        [start] = [point for point in points if point["next"] == ["apply_policy"]]
        one = await client.get(f"/api/tickets/T-1004/checkpoints/{start['checkpoint_id']}", headers=tokens["dana"])
        assert one.json()["values"]["account"]["customer"]["id"] == "cus_0004"
        body = {"checkpoint_id": start["checkpoint_id"], "changes": {"refund_window_month_days": 30}}
        done = await client.post("/api/tickets/T-1004/rehearsals", json=body, headers=tokens["dana"])
        assert done.json()["rehearsal"]["refunded_cents"] == 4900
        listed = (await client.get("/api/tickets/T-1004/rehearsals", headers=tokens["dana"])).json()
        assert [row["who"] for row in listed] == [REVIEWER]
        body["checkpoint_id"] = "none"
        missing = await client.post("/api/tickets/T-1004/rehearsals", json=body, headers=tokens["dana"])
        assert missing.status_code == 404

    visit(bench, scenario)
    assert bench.refunds() == []

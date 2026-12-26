"""The HTTP interface, first by walking over every route it has."""

import re

import httpx
import pytest
from fastapi.routing import APIRoute

from billops.api import create_app
from billops.playground import Playground
from billops.settings import Settings
from tests.conftest import REVIEWER, SECOND


def visit(bench, scenario, playground=None):
    """Runs `scenario(client, runner, tokens)` against the interface in memory."""

    async def go(runner):
        app = create_app(runner, playground)
        app.state.runner = runner
        tokens = {
            "dana": await runner.issue_token(REVIEWER),
            "omar": await runner.issue_token(SECOND),
            "intake": await runner.issue_token("mail-gateway", "intake"),
        }
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://localhost") as client:
            return await scenario(
                client, runner, {name: {"Authorization": f"Bearer {t}"} for name, t in tokens.items()}
            )

    return bench.run(go)


def nothing_started() -> Playground:
    return Playground({}, "http://world", [])


INTAKE = {("POST", "/api/tickets"), ("POST", "/api/tickets/{ticket_id}/answers")}
PUBLIC = {"/api/health", "/api/session", "/api/playground/sign-in"}
ROUTES = sorted(
    (method, route.path)
    for route in create_app(playground=nothing_started()).routes
    if isinstance(route, APIRoute) and route.path not in PUBLIC
    for method in route.methods
)


def test_the_walk_covers_the_interface():
    assert len(ROUTES) == 20


def test_a_page_that_points_its_own_address_here_gets_nothing(bench, monkeypatch):
    """DNS rebinding: such a page has the desk's own origin, so the playground would hand it a reviewer's cookie."""

    async def scenario(client, runner, tokens):
        order = {"json": {"person": REVIEWER}, "headers": {"X-Billops": "page"}}
        for name in ("evil.example", "127.0.0.1.evil.example", "evil.example:8260", ""):
            client.headers["Host"] = name
            assert (await client.post("/api/playground/sign-in", **order)).status_code == 400
            assert (await client.get("/api/health")).status_code == 400
        client.headers["Host"] = "127.0.0.1:8260"
        assert (await client.post("/api/playground/sign-in", **order)).status_code == 200

    visit(bench, scenario, nothing_started())
    monkeypatch.setenv("BILLOPS_ALLOWED_HOSTS", "desk.example, localhost")
    assert Settings.load().allowed_hosts == ("desk.example", "localhost")


def test_a_real_installation_has_no_playground():
    paths = {route.path for route in create_app().routes if isinstance(route, APIRoute)}
    assert not [path for path in paths if "playground" in path]


@pytest.mark.parametrize(("method", "path"), ROUTES)
def test_every_route_wants_the_right_token(bench, method, path):
    address = re.sub(r"\{\w+\}", "T-1001", path)
    right = "intake" if (method, path) in INTAKE else "dana"
    wrong = "dana" if right == "intake" else "intake"

    async def scenario(client, runner, tokens):
        assert (await client.request(method, address)).status_code == 401
        for header in ("Bearer", "Bearer ", "Bearer bo_guess", "Basic ZGFuYTp4"):
            answer = await client.request(method, address, headers={"Authorization": header})
            assert answer.status_code == 401
        assert (await client.request(method, address, headers=tokens[wrong])).status_code == 403
        assert (await client.request(method, address, headers=tokens[right])).status_code not in (401, 403, 500)
        assert await runner.store.tickets() == []

    if path == "/api/playground":
        pytest.skip("needs the outside world on a port")
    playground = nothing_started()
    playground.start_worker = lambda crash_at="": None
    visit(bench, scenario, playground)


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


# The page ------------------------------------------------------------------------------------------------------------

PAGE = {"X-Billops": "page"}


def test_signing_in_on_the_page(bench, tickets):
    async def scenario(client, runner, tokens):
        token = tokens["dana"]["Authorization"].removeprefix("Bearer ")
        assert (await client.get("/api/session")).json()["person"] is None
        for wrong in ("bo_guess", tokens["intake"]["Authorization"].removeprefix("Bearer ")):
            assert (await client.post("/api/session", json={"token": wrong})).status_code == 401
        answer = await client.post("/api/session", json={"token": token})
        cookie = answer.headers["set-cookie"].lower()
        assert "httponly" in cookie
        assert "samesite=strict" in cookie
        assert token not in answer.text

        # From here on the client has the cookie and nothing else.
        assert (await client.get("/api/session")).json()["person"] == REVIEWER
        assert (await client.get("/api/tickets")).status_code == 200
        await runner.submit(tickets["T-1002"])
        [mine] = (await client.get("/api/approvals")).json()
        assert (mine["customer"], mine["passes_to"]) == ("Nora Hale", SECOND)
        assert 23 * 3600 < mine["seconds_left"] <= 24 * 3600
        body = {"verdict": "reject", "proposal": mine["proposal"]}
        # Another site could make the browser send the cookie along at most, never this header.
        assert (await client.post("/api/tickets/T-1002/decision", json=body)).status_code == 401
        assert (await client.post("/api/tickets/T-1002/decision", json=body, headers=PAGE)).status_code == 202
        await runner.drain()
        [entry] = (await client.get("/api/decisions")).json()
        assert entry["what"] == f"Rejected by {REVIEWER}"

        await client.request("DELETE", "/api/session")
        assert (await client.get("/api/tickets")).status_code == 401

    visit(bench, scenario)


def test_the_page_may_load_nothing_from_elsewhere(bench):
    async def scenario(client, runner, tokens):
        answer = await client.get("/api/health")
        policy = answer.headers["content-security-policy"]
        assert "default-src 'none'" in policy
        assert "unsafe" not in policy
        assert "http" not in policy
        assert answer.headers["x-content-type-options"] == "nosniff"

    visit(bench, scenario)


def test_playground_sign_in_only_from_the_page_and_only_for_reviewers(bench):
    async def scenario(client, runner, tokens):
        address = "/api/playground/sign-in"
        assert (await client.post(address, json={"person": REVIEWER})).status_code == 401
        assert (await client.post(address, json={"person": "x@y.example"}, headers=PAGE)).status_code == 409
        assert (await client.post(address, json={"person": REVIEWER}, headers=PAGE)).status_code == 200
        assert (await client.get("/api/tickets")).status_code == 200

    visit(bench, scenario, nothing_started())


def test_question_and_answer_over_http(bench, tickets):
    async def scenario(client, runner, tokens):
        ticket = tickets["T-1008"]
        await client.post("/api/tickets", json=ticket.model_dump(), headers=tokens["intake"])
        await runner.drain()
        shown = (await client.get("/api/tickets/T-1008", headers=tokens["dana"])).json()
        assert (shown["status"], shown["approval"]) == ("asked", None)
        assert shown["asked"]["question"] == "Which payment do you mean?"
        assert 6 * 86400 < shown["asked"]["seconds_left"] <= 7 * 86400
        assert (await client.get("/api/approvals", headers=tokens["dana"])).json() == []

        address = "/api/tickets/T-1008/answers"
        answer = {"id": "A-1", "sender": ticket.sender, "received_on": "2026-12-16", "body": "ch_1117"}
        assert (await client.post(address, json=answer, headers=tokens["dana"])).status_code == 403
        stranger = {**answer, "sender": "ada.lund@customer01.example"}
        assert (await client.post(address, json=stranger, headers=tokens["intake"])).status_code == 409
        for extra in ({"amount_cents": 5000}, {"kind": "none"}, {"approved": True}):
            assert (await client.post(address, json={**answer, **extra}, headers=tokens["intake"])).status_code == 422
        first = await client.post(address, json=answer, headers=tokens["intake"])
        assert (first.status_code, first.json()) == (202, {"id": "A-1", "new": True})
        again = await client.post(address, json=answer, headers=tokens["intake"])
        assert again.json() == {"id": "A-1", "new": False}
        other = {**answer, "id": "A-2", "body": "ch_1116"}
        assert (await client.post(address, json=other, headers=tokens["intake"])).status_code == 409

        await runner.drain()
        shown = (await client.get("/api/tickets/T-1008", headers=tokens["dana"])).json()
        assert (shown["status"], shown["refunded_cents"], shown["asked"]) == ("done", 1200, None)
        assert shown["answers"] == [{"received_on": "2026-12-16", "body": "ch_1117"}]
        assert (
            await client.post("/api/tickets/T-0000/answers", json=answer, headers=tokens["intake"])
        ).status_code == 404

    visit(bench, scenario)
    assert bench.refunds() == [("ch_1117", 1200)]

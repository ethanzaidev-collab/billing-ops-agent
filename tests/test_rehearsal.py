"""Going back to a checkpoint must never touch money, mail or the original run."""

import pytest

from billops import rehearsal
from billops.rehearsal import PolicyChanges, checkpoint_id, history, rehearse
from billops.runner import NotAccepted
from tests.conftest import REVIEWER


async def point_before(runner, ticket_id: str, node: str) -> str:
    return next(checkpoint_id(s) for s in await history(runner, ticket_id) if s.next == (node,))


def finish(bench, tickets, name: str) -> None:
    if bench.submit(tickets[name]) == "waiting":
        bench.answer(name, verdict="reject" if name == "T-1005" else "approve")


@pytest.mark.parametrize("name", [f"T-100{n}" for n in range(1, 8)])
def test_from_every_checkpoint_the_same_policy_gives_the_same_result(bench, tickets, name):
    finish(bench, tickets, name)
    ledger, values = bench.ledger(), bench.values(name)
    assume = "reject" if name == "T-1005" else "approve"

    async def go(runner) -> int:
        points = [s for s in await history(runner, name) if s.next]
        for point in points:
            done = await rehearse(runner, name, checkpoint_id(point), PolicyChanges(), REVIEWER, assume)
            assert done["differs"] == [], point.next
        return len(points)

    assert bench.run(go) >= 6
    assert bench.ledger() == ledger
    assert bench.values(name) == values


def test_another_policy(bench, tickets):
    finish(bench, tickets, "T-1002")
    ledger = bench.ledger()

    async def go(runner) -> dict:
        start = await point_before(runner, "T-1002", "apply_policy")
        return await rehearse(runner, "T-1002", start, PolicyChanges(auto_refund_limit_cents=200_000), REVIEWER)

    done = bench.run(go)
    assert (done["original"]["needs_approval"], done["rehearsal"]["needs_approval"]) == (True, False)
    assert done["differs"] == ["needs_approval"]
    refund, mail = done["would_do"]
    assert refund["body"] == {"charge_id": "ch_1004", "amount_cents": 199_000}
    assert mail["request"] == "/mail"
    said = " ".join(step["what"] for step in done["steps"])
    assert "Would be carried out" in said
    assert "Refunded" not in said
    assert "Reply sent" not in said
    assert bench.ledger() == ledger


def test_the_clause_quoted_in_a_rehearsal_is_the_changed_one(bench, tickets):
    finish(bench, tickets, "T-1004")

    async def go(runner) -> dict:
        start = await point_before(runner, "T-1004", "read_ticket")
        return await rehearse(runner, "T-1004", start, PolicyChanges(refund_window_month_days=30), REVIEWER)

    assert "within 30 days" in bench.run(go)["rehearsal"]["reply"]


def test_without_an_assumption_a_rehearsal_stops_at_the_approval(bench, tickets):
    finish(bench, tickets, "T-1001")

    async def go(runner) -> dict:
        start = await point_before(runner, "T-1001", "apply_policy")
        done = await rehearse(runner, "T-1001", start, PolicyChanges(auto_refund_limit_cents=0), REVIEWER)
        assert await runner.drain() == 0  # no worker ever picks it up
        return done

    done = bench.run(go)
    assert done["rehearsal"]["status"] == "waiting"
    assert done["would_do"] == []


def test_an_assumed_answer_is_not_put_into_anybodys_mouth(bench, tickets):
    finish(bench, tickets, "T-1002")

    async def go(runner) -> dict:
        start = await point_before(runner, "T-1002", "approval")
        return await rehearse(runner, "T-1002", start, PolicyChanges(), REVIEWER, "reject")

    [answer] = [step for step in bench.run(go)["steps"] if step["node"] == "approval"]
    assert answer["by"] == "code"
    assert answer["what"] == "Assumed for this rehearsal: rejected"


def test_too_late_for_another_policy(bench, tickets):
    finish(bench, tickets, "T-1001")

    async def go(runner) -> None:
        start = await point_before(runner, "T-1001", "recheck")
        with pytest.raises(NotAccepted, match="earlier one"):
            await rehearse(runner, "T-1001", start, PolicyChanges(auto_refund_limit_cents=0), REVIEWER)
        end = checkpoint_id((await history(runner, "T-1001"))[-1])
        with pytest.raises(NotAccepted, match="Nothing comes after"):
            await rehearse(runner, "T-1001", end, PolicyChanges(), REVIEWER)

    bench.run(go)


def test_the_recorded_world_has_no_connection():
    world = rehearsal.RecordedWorld(None, None)
    assert not hasattr(world, "_client")


def test_a_rehearsal_hears_the_answers_the_customer_gave(bench, tickets):
    from tests.test_conversation import answer

    bench.submit(tickets["T-1008"])
    assert answer(bench, "T-1008", "The second one please.") == "done"
    ledger, values = bench.ledger(), bench.values("T-1008")

    async def go(runner) -> list[dict]:
        points = [s for s in await history(runner, "T-1008") if s.next]
        return [await rehearse(runner, "T-1008", checkpoint_id(p), PolicyChanges(), REVIEWER) for p in points]

    done = bench.run(go)
    assert len(done) >= 12
    assert all(one["differs"] == [] for one in done)
    assert all(one["rehearsal"]["refunded_cents"] == 1200 for one in done)
    assert done[0]["would_do"][-2]["body"] == {"charge_id": "ch_1117", "amount_cents": 1200}
    assert bench.ledger() == ledger  # one refund, made by the original run
    assert bench.values("T-1008") == values


def test_a_rehearsal_does_not_make_up_an_answer(bench, tickets):
    """Under another policy the question is another one, or comes where there was none. Then the rehearsal ends there."""
    from tests.test_conversation import answer

    bench.submit(tickets["T-1008"])  # asked, and never answered

    async def unanswered(runner) -> dict:
        start = checkpoint_id((await history(runner, "T-1008"))[0])
        return await rehearse(runner, "T-1008", start, PolicyChanges(), REVIEWER)

    done = bench.run(unanswered)
    assert (done["rehearsal"]["status"], done["rehearsal"]["refunded_cents"]) == ("asked", 0)
    assert [call["request"] for call in done["would_do"]] == ["/mail"]

    assert answer(bench, "T-1008", "The second one please.") == "done"

    async def another_question(runner) -> dict:
        # With a window of zero days none of the two payments can be refunded, so nothing is asked at all.
        start = await point_before(runner, "T-1008", "apply_policy")
        return await rehearse(runner, "T-1008", start, PolicyChanges(refund_window_month_days=0), REVIEWER)

    done = bench.run(another_question)
    assert done["rehearsal"]["refunded_cents"] == 0
    assert bench.refunds() == [("ch_1117", 1200)]


def test_an_answer_is_not_replayed_to_another_question(bench, tickets):
    """A rehearsal from the start asks the model again. If it reads the ticket another way, the question is another
    one, and what the customer said to the first is no answer to it."""
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage

    from tests.test_conversation import answer

    bench.submit(tickets["T-1008"])
    assert answer(bench, "T-1008", "The second one please.") == "done"
    replies = ['{"intent": "plan_change"}', "Hi {first_name}, which plan? {plans}"]
    bench.model = GenericFakeChatModel(messages=iter(AIMessage(text) for text in replies))

    async def go(runner) -> dict:
        start = checkpoint_id((await history(runner, "T-1008"))[0])
        return await rehearse(runner, "T-1008", start, PolicyChanges(), REVIEWER)

    done = bench.run(go)
    assert (done["rehearsal"]["status"], done["rehearsal"]["situation"]) == ("asked", "ask_plan")
    assert bench.refunds() == [("ch_1117", 1200)]

"""Who may answer, until when, and what happens when two people answer at once."""

import asyncio
from contextlib import AsyncExitStack
from datetime import timedelta

import pytest
from pydantic import ValidationError

from billops.reviewers import Rota
from billops.runner import NotAccepted, Runner
from tests.conftest import REVIEWER, SECOND, THIRD


def question(bench, ticket_id="T-1002"):
    return bench.run(lambda runner: runner.snapshot(ticket_id)).interrupts[0].value


def let_time_pass(bench, hours: float) -> None:
    bench.clock.offset += timedelta(hours=hours)
    bench.run(lambda runner: runner.drain())


def test_first_answer_counts_even_if_ten_come_at_once(bench, tickets):
    bench.submit(tickets["T-1002"])
    proposal = question(bench)["proposal"]

    async def go() -> list:
        async with AsyncExitStack() as stack:
            runners = [await stack.enter_async_context(bench.open()) for _ in range(5)]
            answers = [
                runners[n % 5].decide("T-1002", REVIEWER, "approve", proposal, amount_cents=1000 + n) for n in range(10)
            ]
            done = await asyncio.gather(*answers, return_exceptions=True)
            await asyncio.gather(*[runner.drain() for runner in runners])
            return done

    done = asyncio.run(go())
    assert sum(answer is None for answer in done) == 1
    assert all(answer is None or isinstance(answer, NotAccepted) for answer in done)
    winner = done.index(None)
    assert bench.refunds() == [("ch_1004", 1000 + winner)]
    assert len(bench.ledger()["requests"]) == 2  # one refund, one mail


def test_an_answer_survives_until_a_worker_comes(bench, tickets):
    """Stored, and then every process is gone."""
    bench.submit(tickets["T-1002"])
    proposal = question(bench)["proposal"]
    bench.run(lambda runner: runner.decide("T-1002", REVIEWER, "approve", proposal))
    assert bench.refunds() == []
    bench.run(lambda runner: runner.drain())
    assert bench.refunds() == [("ch_1004", 199_000)]


def test_unanswered_approval_moves_along_the_list_and_stays_with_the_last(bench, tickets):
    bench.submit(tickets["T-1002"])
    assert question(bench)["reviewer"] == REVIEWER
    let_time_pass(bench, 23)
    assert question(bench)["reviewer"] == REVIEWER
    let_time_pass(bench, 2)
    assert question(bench)["reviewer"] == SECOND
    let_time_pass(bench, 25)
    last = question(bench)
    assert (last["reviewer"], last["due_at"]) == (THIRD, None)
    let_time_pass(bench, 24 * 365)
    assert question(bench) == last

    with pytest.raises(NotAccepted, match="another reviewer"):
        bench.answer("T-1002", reviewer=REVIEWER)
    assert bench.answer("T-1002", reviewer=THIRD) == "done"
    assert bench.refunds() == [("ch_1004", 199_000)]


def test_an_answer_just_before_the_deadline_beats_the_deadline(bench, tickets):
    """The answer is stored in time, but the worker only gets to it when the deadline is over."""
    bench.submit(tickets["T-1002"])
    proposal = question(bench)["proposal"]
    bench.run(lambda runner: runner.decide("T-1002", REVIEWER, "reject", proposal))
    let_time_pass(bench, 48)
    assert bench.status("T-1002") == "done"
    assert bench.values("T-1002")["situation"] == "declined"


def test_an_answer_after_the_deadline_was_taken_is_refused(bench, tickets):
    bench.submit(tickets["T-1002"])
    before = question(bench)
    let_time_pass(bench, 25)
    with pytest.raises(NotAccepted):
        bench.run(lambda runner: runner.decide("T-1002", REVIEWER, "approve", before["proposal"]))
    assert bench.refunds() == []


def test_who_filed_the_ticket_is_skipped_and_cannot_approve(bench, tickets):
    filed = tickets["T-1002"].model_copy(update={"filed_by": REVIEWER.upper()})
    bench.submit(filed)
    assert question(bench)["reviewer"] == SECOND
    with pytest.raises(NotAccepted, match="own ticket"):
        bench.answer("T-1002", reviewer=REVIEWER)


def test_nobody_left_to_approve_ends_on_the_list_of_failed(bench, tickets):
    bench.rota = Rota(approval_timeout_hours=1, reviewers=["a@quillmere.example", tickets["T-1002"].sender])
    bench.submit(tickets["T-1002"].model_copy(update={"filed_by": "a@quillmere.example"}))
    row = bench.run(lambda runner: runner.store.ticket("T-1002"))
    assert row["queue"] == "failed"
    assert "no reviewer" in row["last_error"]
    assert bench.refunds() == []


def test_a_person_cannot_pass_as_the_deadline(bench, tickets):
    bench.submit(tickets["T-1002"])
    with pytest.raises(NotAccepted, match="Only the system"):
        bench.answer("T-1002", verdict="pass_on")
    assert question(bench)["reviewer"] == REVIEWER


def test_refused_attempts_are_on_record(bench, tickets):
    bench.submit(tickets["T-1002"])
    with pytest.raises(NotAccepted):
        bench.answer("T-1002", reviewer=SECOND)
    [event] = bench.run(lambda runner: runner.store.events("T-1002"))
    assert event["who"] == SECOND
    assert "another reviewer" in event["what"]


# Tokens --------------------------------------------------------------------------------------------------------------


def test_tokens(bench):
    async def go(runner: Runner) -> None:
        token = await runner.issue_token(REVIEWER.upper())
        assert await runner.who_is(token) == {"person": REVIEWER, "role": "reviewer"}
        for wrong in ("", token[:-1], token + "x", token.lower()):
            assert await runner.who_is(wrong) is None
        stored = await runner.store.fetch("SELECT * FROM access_tokens")
        assert token not in str(stored)
        with pytest.raises(NotAccepted):
            await runner.issue_token("mallory@elsewhere.example")
        assert await runner.store.revoke_tokens(REVIEWER) == 1
        assert await runner.who_is(token) is None

    bench.run(go)


def test_a_reviewer_taken_off_the_list_is_out_at_once(bench):
    token = bench.run(lambda runner: runner.issue_token(REVIEWER))
    bench.rota = Rota(approval_timeout_hours=24, reviewers=[SECOND, THIRD])
    assert bench.run(lambda runner: runner.who_is(token)) is None


@pytest.mark.parametrize("reviewers", [["one@x.example"], ["one@x.example", " One@x.example"]])
def test_a_list_that_cannot_work_is_refused(reviewers):
    with pytest.raises(ValidationError):
        Rota(approval_timeout_hours=24, reviewers=reviewers)

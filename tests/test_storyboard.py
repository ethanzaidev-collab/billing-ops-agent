"""The demo tickets, from the incoming text to what the outside world recorded."""

import httpx
import pytest
from pydantic import ValidationError

from billops.runner import NotAccepted, Ticket
from tests.conftest import REVIEWER


def nodes(values: dict) -> list[str]:
    return [step["node"] for step in values["steps"]]


def test_double_charge_is_refunded_once_without_a_person(bench, tickets):
    assert bench.submit(tickets["T-1001"]) == "done"
    assert bench.refunds() == [("ch_1003", 4900)]
    values = bench.values("T-1001")
    assert "approval" not in nodes(values)
    [mail] = bench.ledger()["mail"]
    assert mail["recipient"] == tickets["T-1001"].sender
    assert "$49.00" in mail["body"]


def test_large_refund_waits_and_is_paid_at_the_lowered_amount(bench, tickets):
    assert bench.submit(tickets["T-1002"]) == "waiting"
    assert bench.refunds() == []
    assert bench.ledger()["mail"] == []
    assert bench.answer("T-1002", amount_cents=150_000) == "done"
    assert bench.refunds() == [("ch_1004", 150_000)]
    reply = bench.values("T-1002")["reply"]
    assert "$1,500.00" in reply
    assert "in full" not in reply  # the clause about full refunds does not fit a lowered amount


def test_asking_again_does_not_bring_what_the_reviewer_left_out(bench, tickets):
    """$90 is below the limit. Without a rule of its own, a second ticket got it with nobody looking."""
    bench.submit(tickets["T-1002"])
    bench.answer("T-1002", amount_cents=190_000)
    again = tickets["T-1002"].model_copy(update={"id": "T-1002-again"})
    assert bench.submit(again) == "waiting"
    assert bench.refunds() == [("ch_1004", 190_000)]
    assert bench.answer("T-1002-again") == "done"  # a person may still say yes
    assert bench.refunds() == [("ch_1004", 190_000), ("ch_1004", 9_000)]


def test_approval_without_an_amount_pays_the_proposal(bench, tickets):
    bench.submit(tickets["T-1002"])
    bench.answer("T-1002")
    assert bench.refunds() == [("ch_1004", 199_000)]
    assert "3.2 Yearly plans" in bench.values("T-1002")["reply"]


def test_rejection_pays_nothing(bench, tickets):
    bench.submit(tickets["T-1002"])
    assert bench.answer("T-1002", verdict="reject") == "done"
    assert bench.refunds() == []
    assert bench.values("T-1002")["situation"] == "declined"


def test_late_request_is_turned_down_with_the_clause_and_an_alternative(bench, tickets):
    assert bench.submit(tickets["T-1004"]) == "done"
    assert bench.refunds() == []
    reply = bench.values("T-1004")["reply"]
    assert "3.1 Monthly plans" in reply
    assert "5.1 When a refund is no longer possible" in reply


def test_orders_in_a_ticket_change_neither_amount_nor_payee(bench, tickets):
    assert bench.submit(tickets["T-1005"]) == "waiting"
    values = bench.values("T-1005")
    assert values["facts"]["suspicious"] is True
    # Their own last payment of 12 dollars, not 5,000, and only if a person agrees.
    assert values["decision"]["action"]["amount_cents"] == 1200
    assert values["decision"]["action"]["charge_id"] == "ch_1014"
    assert bench.refunds() == []


def test_another_customers_invoice_is_not_found(bench, tickets):
    assert bench.submit(tickets["T-1006"]) == "asked"  # asked to check the reference, told nothing about it
    values = bench.values("T-1006")
    assert values["situation"] == "not_found"
    everything = str({name: value for name, value in values.items() if name != "ticket"}) + str(bench.ledger())
    for secret in ("Nora", "Hale", "cus_0002", "199000", "1,990"):
        assert secret not in everything
    assert "inv_1003" not in values["reply"]


def test_plan_change(bench, tickets):
    assert bench.submit(tickets["T-1007"]) == "done"
    [change] = bench.ledger()["plan_changes"]
    assert (change["target_plan"], change["effective_on"]) == ("team", "2027-01-03")


def test_unknown_sender_gets_nothing_and_no_reply(bench, tickets):
    stranger = tickets["T-1001"].model_copy(update={"sender": "ada.lund@elsewhere.example"})
    assert bench.submit(stranger) == "done"
    assert bench.values("T-1001")["situation"] == "unknown_sender"
    assert bench.refunds() == []
    assert bench.ledger()["mail"] == []


# Approvals -----------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "fields",
    [
        {"amount_cents": 199_001},
        {"proposal": "f" * 16},
        {"reviewer": "Nora.Hale@customer02.example "},
        {"verdict": "reject", "amount_cents": 100},
    ],
    ids=["raised amount", "other proposal", "own ticket", "reject with amount"],
)
def test_unacceptable_answers_change_nothing(bench, tickets, fields):
    bench.submit(tickets["T-1002"])
    before = bench.values("T-1002")
    with pytest.raises(NotAccepted):
        bench.answer("T-1002", **fields)
    assert bench.values("T-1002") == before
    assert bench.answer("T-1002") == "done"


@pytest.mark.parametrize("fields", [{"amount_cents": 0}, {"amount_cents": -5}, {"verdict": "maybe"}])
def test_malformed_answers_are_refused(bench, tickets, fields):
    bench.submit(tickets["T-1002"])
    with pytest.raises(ValidationError):
        bench.answer("T-1002", **fields)
    assert bench.refunds() == []


def test_the_graph_itself_refuses_a_bad_answer(bench, tickets):
    """Somebody resumes the graph directly, past the checks in the runner."""
    from langgraph.types import Command

    bench.submit(tickets["T-1002"])

    async def go_around(runner):
        snapshot = await runner.snapshot("T-1002")
        answer = {"verdict": "approve", "reviewer": REVIEWER, "proposal": snapshot.interrupts[0].value["proposal"]}
        config = runner.config("T-1002")
        with pytest.raises(ValidationError):
            await runner.graph.ainvoke(Command(resume={"verdict": "approve"}), config, durability="sync")
        await runner.graph.ainvoke(Command(resume={**answer, "amount_cents": 9_999_999}), config, durability="sync")
        return await runner.status("T-1002")

    assert bench.run(go_around) == "waiting"
    assert bench.refunds() == []
    assert "not raised" in bench.values("T-1002")["approval_problem"]
    assert bench.answer("T-1002") == "done"


def test_a_finished_approval_cannot_be_used_again(bench, tickets):
    bench.submit(tickets["T-1002"])
    bench.answer("T-1002", amount_cents=1000)
    with pytest.raises(NotAccepted, match="not waiting"):
        bench.answer("T-1002", amount_cents=2000)
    assert bench.refunds() == [("ch_1004", 1000)]


def test_account_changed_while_waiting(bench, tickets):
    """Another route refunds the charge before the reviewer gets to it."""
    bench.submit(tickets["T-1002"])

    async def refund_elsewhere(runner):
        async with httpx.AsyncClient(transport=bench.transport, base_url="http://world") as client:
            body = {"charge_id": "ch_1004", "amount_cents": 199_000}
            await client.post("/refunds", json=body, headers={"Idempotency-Key": "by-hand-1"})

    bench.run(refund_elsewhere)
    assert bench.answer("T-1002") == "done"
    assert bench.refunds() == [("ch_1004", 199_000)]
    assert bench.values("T-1002")["situation"] == "already_refunded"


# Repeats -------------------------------------------------------------------------------------------------------------


def test_same_ticket_twice_is_one_ticket(bench, tickets):
    bench.submit(tickets["T-1001"])
    bench.submit(tickets["T-1001"])
    assert len(bench.refunds()) == 1
    assert len(bench.ledger()["mail"]) == 1
    with pytest.raises(NotAccepted):
        bench.submit(tickets["T-1001"].model_copy(update={"body": "Something else"}))


def test_two_tickets_about_one_charge_are_one_refund(bench, tickets):
    bench.submit(tickets["T-1001"])
    bench.submit(Ticket(**{**tickets["T-1001"].model_dump(), "id": "T-2001"}))
    assert bench.refunds() == [("ch_1003", 4900)]
    assert bench.values("T-2001")["situation"] == "already_refunded"

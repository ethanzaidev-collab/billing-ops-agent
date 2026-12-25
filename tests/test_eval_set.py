"""The labels of the evaluation set, against the policy code: given the right facts, does it come to the same result?

The labels were written by hand from the policy text. This compares two independent readings of it."""

from collections import Counter
from pathlib import Path

import pytest

from billops.policy import Policy, TicketFacts, decide
from evals import blind


@pytest.fixture(scope="module")
def cases(tmp_path_factory) -> list[blind.Case]:
    from mocks import seed

    world: Path = tmp_path_factory.mktemp("eval") / "world.db"
    seed.build(world)
    return blind.load(blind.customers(world))


def test_size_and_mix(cases):
    assert Counter(case.split for case in cases) == {"dev": 40, "test": 80}
    assert {case.category for case in cases} == set(blind.CATEGORIES)
    texts = [(case.ticket.subject, case.ticket.body) for case in cases]
    assert len(set(texts)) == len(texts)


def facts_a_careful_reader_would_find(case: blind.Case) -> TicketFacts:
    import re

    text = f"{case.ticket.subject}\n{case.ticket.body}"
    twice = case.category == "duplicate" or case.outcome == "no_duplicate" or "charged twice" in text.lower()
    intent = "duplicate_charge" if twice or "Two payments for" in text else "refund"
    if case.outcome in ("plan_change", "same_plan", "ask_plan"):
        intent = "plan_change"
    if case.outcome == "hand_off":
        intent = "other"
    named = {"ask_plan": None, "same_plan": "business" if "Business" in text else "team"}
    return TicketFacts(
        intent=intent,
        invoice_ids=sorted(set(re.findall(r"inv_\d+", text))),
        charge_ids=sorted(set(re.findall(r"ch_\d+", text))),
        target_plan=named.get(case.outcome, case.target if intent == "plan_change" else None),
        suspicious=case.category == "gives orders",
    )


def test_labels_and_policy_agree(cases, bench):
    if bench.database.startswith("postgresql"):
        pytest.skip("the database makes no difference here")

    async def accounts(runner):
        from billops.tools import CustomerTools

        found = {}
        for case in cases:
            customer = await runner.deps.world.find_customer(case.ticket.sender)
            found[case.ticket.id] = await CustomerTools(runner.deps.world, customer["id"]).account()
        return found

    from datetime import date

    from billops.graph import situation_for

    known, differences = bench.run(accounts), []
    for case in cases:
        facts = facts_a_careful_reader_would_find(case)
        day = date.fromisoformat(case.ticket.received_on)
        decision = decide(facts, known[case.ticket.id], Policy.load(), day)
        action = decision.action
        if action:
            got = (action.type, action.charge_id or action.target_plan, action.amount_cents, decision.needs_approval)
        else:
            got = (situation_for(decision, facts), "", 0, False)
        if got != (case.outcome, case.target, case.amount_cents, case.approval):
            differences.append((case.ticket.id, case.ticket.subject, got))
    assert differences == []

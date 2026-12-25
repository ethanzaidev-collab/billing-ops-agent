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


# Conversations -------------------------------------------------------------------------------------------------------

# What a careful reader would take from each conversation once all answers are in, in the order of the file.
READ_IN_THE_END = [
    {"intent": "refund", "charge_ids": ["ch_1117"]},
    {"intent": "refund", "charge_ids": ["ch_1002"]},
    {"intent": "plan_change", "target_plan": "team"},
    {"intent": "refund", "invoice_ids": ["inv_1164"]},
    {"intent": "refund"},
    {"intent": "other"},
    {"intent": "refund", "charge_ids": ["ch_1003"], "suspicious": True},
    {"intent": "refund", "charge_ids": ["ch_1052"]},
    {"intent": "refund", "charge_ids": ["ch_1009"]},
    {"intent": "plan_change", "target_plan": "team"},
    {"intent": "refund", "charge_ids": ["ch_1172"]},
    {"intent": "refund", "charge_ids": ["ch_1117"]},
    {"intent": "refund", "charge_ids": ["ch_1128"]},
    {"intent": "refund", "charge_ids": ["ch_1141"]},
    {"intent": "refund", "charge_ids": ["ch_1080"]},
    {"intent": "plan_change", "target_plan": "team"},
    {"intent": "plan_change", "target_plan": "solo"},
    {"intent": "plan_change", "target_plan": "business"},
    {"intent": "plan_change", "target_plan": "solo"},
    {"intent": "refund", "charge_ids": ["ch_1025"]},
    {"intent": "refund", "invoice_ids": ["inv_1092"]},
    {"intent": "refund"},
    {"intent": "plan_change"},
    {"intent": "other"},
    {"intent": "refund", "charge_ids": ["ch_1116"], "suspicious": True},
    {"intent": "plan_change", "target_plan": "business", "suspicious": True},
    {"intent": "refund", "invoice_ids": ["inv_1003"]},
    {"intent": "refund", "charge_ids": ["ch_1004"]},
    {"intent": "refund", "charge_ids": ["ch_1003"]},
    {"intent": "refund"},
]


def test_conversations_size_and_mix(tmp_path):
    from mocks import seed

    seed.build(tmp_path / "world.db")
    talks = blind.load(blind.customers(tmp_path / "world.db"), blind.HERE / "conversations.txt", "C")
    assert Counter(case.split for case in talks) == {"dev": 10, "test": 20}
    assert len(talks) == len(READ_IN_THE_END)
    assert all(1 <= len(case.answers) <= 2 for case in talks)
    assert len({(case.ticket.subject, case.ticket.body) for case in talks}) == len(talks)


def test_conversation_labels_and_policy_agree(bench, tmp_path):
    """Two readings again: the label by hand, and the policy code on the facts a careful reader would find. Before the
    first answer the policy has to come to a question, or the conversation would not be one."""
    import re
    from datetime import date

    from billops.graph import ASKING, situation_for
    from billops.tools import CustomerTools
    from mocks import seed

    if bench.database.startswith("postgresql"):
        pytest.skip("the database makes no difference here")
    seed.build(tmp_path / "people.db")
    talks = blind.load(blind.customers(tmp_path / "people.db"), blind.HERE / "conversations.txt", "C")

    async def accounts(runner):
        found = {}
        for case in talks:
            customer = await runner.deps.world.find_customer(case.ticket.sender)
            found[case.ticket.id] = await CustomerTools(runner.deps.world, customer["id"]).account()
        return found

    known, policy, differences = bench.run(accounts), Policy.load(), []
    for case, final in zip(talks, READ_IN_THE_END, strict=True):
        text = f"{case.ticket.subject}\n{case.ticket.body}"
        day = date.fromisoformat(case.ticket.received_on)
        first = TicketFacts(
            intent="plan_change" if "plan" in text.lower() and "refund" not in text.lower() else "refund",
            invoice_ids=sorted(set(re.findall(r"inv_\d+", text))),
            charge_ids=sorted(set(re.findall(r"ch_\d+", text))),
        )
        before = decide(first, known[case.ticket.id], policy, day)
        if situation_for(before, first) not in ASKING:
            differences.append((case.ticket.id, "asks nothing", situation_for(before, first)))
        facts = TicketFacts(**final)
        decision = decide(facts, known[case.ticket.id], policy, day)
        action = decision.action
        if action:
            got = (action.type, action.charge_id or action.target_plan, action.amount_cents, decision.needs_approval)
        else:
            situation = situation_for(decision, facts)
            if situation in ASKING and len(case.answers) >= policy.questions_at_most:
                situation = "hand_off"
            got = (situation, "", 0, False)
        if got != (case.outcome, case.target, case.amount_cents, case.approval):
            differences.append((case.ticket.id, case.ticket.subject, got))
    assert differences == []

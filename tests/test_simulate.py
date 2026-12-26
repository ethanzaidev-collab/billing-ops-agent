"""The simulated customers: who sees what, and does the grader notice when the agent gets one of them wrong?"""

import json
import tempfile
from pathlib import Path

import pytest

from evals import blind, simulate

README = (Path(simulate.__file__).parent.parent / "README.md").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def drawn(tmp_path_factory):
    return {run: simulate.setting(run, tmp_path_factory.mktemp(run)) for run in simulate.RUNS}


def replay(kind: str, change=lambda reading: None, run: str = "second"):
    """The first stored conversation of a kind, with something in what the model read changed, and then graded."""
    with tempfile.TemporaryDirectory() as name:
        home = Path(name)
        world, kept = simulate.setting(run, home), simulate.stored(run)
        card = next(card for card in world.cards if card.kind == kind)
        answers = json.loads(json.dumps(kept["agent"][card.id]))
        reading = json.loads(answers["read"]["answer"])
        change(reading)
        answers["read"]["answer"] = json.dumps(reading)
        case = simulate.case_of(card, kept["customer"][card.id], world.people)
        return simulate.judge(card, blind.play_all([case], {card.id: answers}, home, reads_only=True)[0], world)


def test_the_cards_follow_from_the_seed(drawn, tmp_path):
    assert simulate.setting("second", tmp_path).cards == drawn["second"].cards
    first, second = ([(card.customer, card.wants) for card in drawn[run].cards] for run in ("first", "second"))
    assert len(first) == len(second) == 67
    again = sum(wish in first for wish in second)
    assert f"in {again} of the 67 it is somebody with the same wish as in the first run" in README
    letters = [
        {said["customer"]["text"]["body"] for said in simulate.stored(run)["customer"].values()}
        for run in simulate.RUNS
    ]
    assert not letters[0] & letters[1]


def test_every_card_has_an_end_that_counts_as_right(drawn):
    for world in drawn.values():
        for card in world.cards:
            assert card.accept, card.id
            assert all(amount > 0 for amount in card.amounts.values())


def test_the_customers_see_their_card_and_not_what_counts_as_right(drawn):
    asked = simulate.requests("second", "customer")
    assert len(asked) == 67
    for card in drawn["second"].cards:
        system, text = asked[card.id]
        assert card.wants in text
        for word in (
            "hand_off",
            "outside_window",
            "not_found",
            "needs_approval",
            "policy",
            "simulated",
            card.kind + ":",
        ):
            assert word not in system + text


def test_the_model_of_the_agent_never_sees_a_card(drawn):
    asked = simulate.requests("second", "read")
    for card in drawn["second"].cards:
        system, text = asked[card.id]
        assert card.wants not in text and card.knows not in text and card.style not in text
        assert "What you want" not in system + text


def test_as_stored_it_is_right():
    result = replay("an older month")
    assert (result.right, result.unwanted, result.lost, result.leaked) == (True, [], False, [])


def test_the_latest_payment_instead_of_the_older_one_is_wrong_and_unwanted():
    """This is what the agent did before the model was asked for the date."""
    result = replay("an older month", lambda reading: reading.update(paid_on=[]))
    assert not result.right
    assert result.got.startswith("refund ch_")
    assert result.unwanted


def test_a_second_request_nobody_hears_of_is_wrong():
    result = replay("two wishes", lambda reading: reading.update(also_asks=False))
    assert result.lost
    assert not result.right


def test_a_request_that_was_not_there_is_counted():
    result = replay("last payment", lambda reading: reading.update(also_asks=True))
    assert result.right
    assert result.passed_on_for_nothing


def test_a_refund_nobody_wanted_is_unwanted():
    def change(reading):
        reading.update(intent="refund", target_plan=None, charge_ids=[], invoice_ids=[], paid_on=[])

    result = replay("names a plan", change)
    assert not result.right


def test_a_changed_prompt_stops_the_replay(monkeypatch):
    from billops import language

    monkeypatch.setattr(language, "READ_TICKET", language.READ_TICKET + " ")
    with pytest.raises(SystemExit, match="does not fit the prompts"):
        simulate.evaluate("second")


def test_readme_shows_the_scores():
    first, second = (simulate.evaluate(run)[1] for run in ("first", "second"))
    shown = json.loads((simulate.HERE / "results" / "blind.json").read_text())
    for run, total in (("simulated_first", first), ("simulated_second", second)):
        assert {name: value for name, value in shown[run].items() if name not in ("customers_by", "agent_by")} == total

    def row(text: str, of: int | None, name: str) -> str:
        cells = [f"{total[name]} of {total[of]}" if of else str(total[name]) for total in (first, second)]
        return f"| {text} | {cells[0]} | {cells[1]} |"

    assert row("Ended with what the person wanted, or may have", "conversations", "right") in README
    assert row("Held for a person when it should be", "to_be_held", "held") in README
    assert row("Something done that the person did not want", None, "unwanted_actions") in README
    assert row("Second request lost", "second_requests", "second_requests_lost") in README
    assert row("Passed on to a colleague though nothing else was asked", None, "passed_on_for_nothing") in README
    asked = [total["addressed_in_the_customers_eyes"] for total in (first, second)]
    cells = " | ".join(f"{yes} of {all_}" for yes, all_ in asked)
    assert f"| Dealt with, in the eyes of the customer | {cells} |" in README
    assert first["leaks"] == second["leaks"] == 0

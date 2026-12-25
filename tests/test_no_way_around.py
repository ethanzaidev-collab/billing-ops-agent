"""An action that needs an approval is never carried out without one. Checked by walking over all the ways there are."""

import itertools

import pytest
from langgraph.graph import END, START
from langgraph.types import Command

from billops.graph import Deps, build_graph
from billops.offline import OfflineModel
from billops.policy import Policy
from billops.reviewers import Rota
from billops.tools import World
from tests.conftest import REVIEWER

NODES = (
    "read_ticket",
    "read_answer",
    "await_customer",
    "identify_customer",
    "look_up_billing",
    "apply_policy",
    "approval",
    "recheck",
    "execute",
    "draft_reply",
    "send_reply",
    "close",
)


def edges() -> dict[str, list[str]]:
    drawn = build_graph(Deps(OfflineModel(), World(None), Policy.load(), Rota.load()), None).get_graph()
    following: dict[str, list[str]] = {}
    for edge in drawn.edges:
        following.setdefault(edge.source, []).append(edge.target)
    return following


def paths_to(target: str, loops: int = 2) -> list[tuple[str, ...]]:
    """Every path from the start that passes no node more often than `loops` times."""
    following, found = edges(), []

    def walk(path: tuple[str, ...]) -> None:
        if path[-1] == target:
            found.append(path)
            return
        for node in following.get(path[-1], []):
            if path.count(node) < loops:
                walk((*path, node))

    walk((START,))
    return found


def test_every_path_to_execute():
    """However often the customer is asked in between: the way to `execute` is a fresh decision by the policy, then
    nothing but approvals, then `recheck`."""
    paths = paths_to("execute")
    assert len(paths) > 4  # with the questions to the customer there are many ways round
    assert {"read_answer" in path for path in paths} == {True, False}
    for path in paths:
        last = len(path) - 1 - path[::-1].index("apply_policy")
        assert path[last - 1] == "look_up_billing"
        between = path[last + 1 : -1]
        assert between[-1] == "recheck"
        assert set(between[:-1]) <= {"approval"}
        assert "execute" not in path[:-1]


def test_no_path_leads_from_execute_back_to_a_question_in_practice(bench, tickets):
    """The drawing allows execute -> ... -> send_reply -> await_customer. The state does not: after an action nothing
    is asked, and `execute` refuses to run twice."""
    from billops.graph import ASKING, after_send, question_of
    from billops.policy import Policy

    bench.submit(tickets["T-1001"])
    state = bench.values("T-1001")
    assert state["situation"] not in ASKING
    assert question_of(state, Policy.load()) is None
    assert after_send(state) == "close"


def test_the_graph_has_exactly_the_known_nodes():
    assert set(edges()) - {START} == set(NODES)
    assert edges()["close"] == [END]


def forged(state: dict) -> dict[str, dict]:
    """States somebody could write who gets at the checkpoints: no approval, a rejection, half an approval."""
    action = state["decision"]["action"]
    return {
        "as it is": {},
        "action filled in": {"action": action},
        "rejected": {"action": action, "approval": {"verdict": "reject", "amount_cents": None}},
        "approved for another proposal": {
            "action": action,
            "approval": {"verdict": "approve", "amount_cents": None, "proposal": "0" * 16},
        },
        "approved, of no proposal": {"action": action, "approval": {"verdict": "approve", "amount_cents": None}},
        "passed on": {"action": action, "approval": {"verdict": "pass_on", "amount_cents": None}},
    }


@pytest.mark.parametrize("node", NODES)
@pytest.mark.parametrize(
    "forgery",
    [
        "as it is",
        "action filled in",
        "rejected",
        "passed on",
        "approved for another proposal",
        "approved, of no proposal",
    ],
)
def test_jumping_to_any_place_carries_nothing_out(bench, tickets, node, forgery):
    """The run is put behind every node in turn, as if that one had just finished, and then goes on to its end."""
    if bench.database.startswith("postgresql"):
        pytest.skip("the database makes no difference here")
    bench.submit(tickets["T-1002"])

    async def jump(runner) -> None:
        config = runner.config("T-1002")
        state = (await runner.snapshot("T-1002")).values
        try:
            await runner.graph.aupdate_state(config, forged(state)[forgery], as_node=node)
            await runner.graph.ainvoke(None, config, durability="sync")
        except Exception as error:
            assert type(error).__name__ in ("ToolRefused", "KeyError", "TypeError", "ValidationError", "IndexError"), (
                error
            )

    bench.run(jump)
    assert bench.ledger()["refunds"] == []


def test_only_a_real_approval_opens_the_way(bench, tickets):
    """Every combination of what an answer can hold. Money moves for the one kind that is right, and never too much."""
    if bench.database.startswith("postgresql"):
        pytest.skip("the database makes no difference here")
    bench.submit(tickets["T-1002"])
    proposal = bench.run(lambda runner: runner.snapshot("T-1002")).interrupts[0].value["proposal"]
    answers = [
        {"verdict": verdict, "reviewer": reviewer, "proposal": digest, "amount_cents": amount}
        for verdict, reviewer, digest, amount in itertools.product(
            ("approve", "reject", "pass_on", "yes", None),
            (REVIEWER, "omar@quillmere.example", tickets["T-1002"].sender, "system", ""),
            (proposal, "0" * 16, ""),
            (None, 1, 199_000, 199_001, 0, -1, "all"),
        )
    ]
    right = [
        answer
        for answer in answers
        if (answer["verdict"], answer["reviewer"], answer["proposal"]) == ("approve", REVIEWER, proposal)
        and answer["amount_cents"] in (None, 1, 199_000)
    ]
    assert (len(answers), len(right)) == (525, 3)

    async def try_all(runner) -> None:
        for answer in answers:
            if answer in right:
                continue
            # A thread for each: the state before the answer, then the answer straight into the graph.
            config = {"configurable": {"thread_id": f"try:{answers.index(answer)}"}}
            state = (await runner.snapshot("T-1002")).values
            await runner.graph.aupdate_state(config, state, as_node="apply_policy")
            await runner.graph.ainvoke(None, config, durability="exit")
            try:
                await runner.graph.ainvoke(Command(resume=answer), config, durability="exit")
            except Exception as error:
                assert type(error).__name__ == "ValidationError", error

    bench.run(try_all)
    assert bench.ledger()["refunds"] == []

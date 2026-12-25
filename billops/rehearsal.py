"""Looking back at a ticket checkpoint by checkpoint, and running it again from one of them under another policy.

Going back in LangGraph runs the nodes after that point for real: a refund node would send a refund. It also makes the
new branch the latest state of the thread. So a rehearsal gets a thread of its own and a world that is made of what the
original run saw and that carries nothing out. It cannot reach the payment provider: it has no connection to it.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from typing import Any, Literal

from langgraph.types import Command, StateSnapshot
from pydantic import BaseModel, ConfigDict, Field

from billops.graph import ApprovalAnswer, CustomerAnswer, build_graph
from billops.models import ModelRefused, ModelUnavailable
from billops.policy import Policy
from billops.runner import NotAccepted, NotFound, Runner, cost_of, status_of
from billops.store import rehearsal_thread
from billops.tools import World


class PolicyChanges(BaseModel):
    """What a rehearsal may change. Everything left out stays as it is today."""

    model_config = ConfigDict(extra="forbid")

    auto_refund_limit_cents: int | None = Field(default=None, ge=0, le=100_000_000)
    duplicate_window_days: int | None = Field(default=None, ge=0, le=3650)
    refund_window_month_days: int | None = Field(default=None, ge=0, le=3650)
    refund_window_year_days: int | None = Field(default=None, ge=0, le=3650)

    def apply(self, policy: Policy) -> Policy:
        changed = policy.model_dump()
        for name in ("auto_refund_limit_cents", "duplicate_window_days"):
            if getattr(self, name) is not None:
                changed[name] = getattr(self, name)
        for interval in ("month", "year"):
            days = getattr(self, f"refund_window_{interval}_days")
            if days is not None:
                changed["refund_window_days"][interval] = days
        return Policy.model_validate(changed)


class RecordedWorld(World):
    """Answers lookups with what the original run was told, and writes down what would have been done."""

    def __init__(self, customer: dict[str, Any] | None, account: dict[str, Any] | None):
        self._customer, self._account = customer, account
        self.would_do: list[dict[str, Any]] = []

    async def call(self, method: str, path: str, *, key: str | None = None, **kwargs: Any) -> Any:
        if method == "POST":
            self.would_do.append({"request": path, "key": key, "body": kwargs["json"]})
            return {"repeat": False}
        if path == "/customers":
            return [self._customer] if self._customer else []
        if self._account is None:
            raise NotAccepted("The original run never saw the account, so there is nothing to rehearse with.")
        return self._account


async def history(runner: Runner, ticket_id: str) -> list[StateSnapshot]:
    """Oldest first."""
    await runner.known(ticket_id)
    return [snapshot async for snapshot in runner.graph.aget_state_history(runner.config(ticket_id))][::-1]


def checkpoint_id(snapshot: StateSnapshot) -> str:
    return snapshot.config["configurable"]["checkpoint_id"]


def outline(snapshot: StateSnapshot) -> dict[str, Any]:
    steps = snapshot.values.get("steps", [])
    return {
        "checkpoint_id": checkpoint_id(snapshot),
        "at": snapshot.created_at,
        "after": steps[-1]["node"] if steps else None,
        "steps": len(steps),
        "next": list(snapshot.next),
        "policy_still_open": "apply_policy" not in {step["node"] for step in steps} and bool(snapshot.next),
    }


async def rehearse(
    runner: Runner,
    ticket_id: str,
    start: str,
    changes: PolicyChanges,
    who: str,
    assume: Literal["approve", "reject"] | None = None,
) -> dict[str, Any]:
    """Runs the ticket again from the checkpoint `start`. An approval ends it, unless an answer is assumed. So does a
    question to the customer, unless it is one they answered in the original run."""
    past = await history(runner, ticket_id)
    origin = next((snapshot for snapshot in past if checkpoint_id(snapshot) == start), None)
    if origin is None:
        raise NotFound(f"Ticket {ticket_id} has no checkpoint {start}")
    steps = origin.values.get("steps", [])
    if not origin.next:
        raise NotAccepted("Nothing comes after this checkpoint.")
    policy = changes.apply(runner.deps.policy)
    if policy != runner.deps.policy and "apply_policy" in {step["node"] for step in steps}:
        raise NotAccepted("The policy was applied before this checkpoint. Start from an earlier one to change it.")

    world = RecordedWorld(
        next((s.values["customer"] for s in past if s.values.get("customer")), None),
        next((s.values["account"] for s in past if s.values.get("account")), None),
    )
    graph = build_graph(replace(runner.deps, world=world, policy=policy, rehearsal=True), runner.store.checkpointer)
    rehearsal_id = uuid.uuid4().hex
    config: dict[str, Any] = {"configurable": {"thread_id": rehearsal_thread(rehearsal_id)}}
    # Recorded before it runs: whatever happens next, the thread can be found and erased with its ticket.
    await runner.store.put_rehearsal(rehearsal_id, ticket_id, who, {"finished": False})

    begin: dict[str, Any] | None = None
    if steps:
        # Continue as if the last node that ran had just written this state.
        await graph.aupdate_state(config, origin.values, as_node=steps[-1]["node"])
        if (await graph.aget_state(config)).next != origin.next:
            raise NotAccepted("This checkpoint cannot be continued on its own.")
    else:
        begin = {"ticket": json.loads((await runner.known(ticket_id))["content"])}
    try:
        await graph.ainvoke(begin, config, durability="sync")
    except (ModelUnavailable, ModelRefused) as error:
        raise NotAccepted(f"The model did not answer ({error}).") from error
    # Where the original run got an answer from the customer to the same question, the rehearsal gets it too. To a
    # question that was never asked, nobody knows the answer, and the rehearsal ends there.
    recorded, assumed = past[-1].values.get("answers", []), False
    while True:
        snapshot = await graph.aget_state(config)
        status, had = status_of(snapshot), len(snapshot.values.get("answers", []))
        if status == "waiting" and assume and not assumed:
            question, assumed = snapshot.interrupts[0], True
            answer: BaseModel = ApprovalAnswer(
                verdict=assume, reviewer=question.value["reviewer"], proposal=question.value["proposal"]
            )
        elif status == "asked" and had < len(recorded) and recorded[had]["asked"] == snapshot.values["asked"]:
            question, entry = snapshot.interrupts[0], recorded[had]
            answer = CustomerAnswer(kind="answer", id=entry["id"], received_on=entry["received_on"], body=entry["body"])
        else:
            break
        try:
            await graph.ainvoke(Command(resume={question.id: answer.model_dump()}), config, durability="sync")
        except (ModelUnavailable, ModelRefused) as error:
            raise NotAccepted(f"The model did not answer ({error}).") from error

    before, after = result_of(past[-1]), result_of(snapshot)
    content = {
        "finished": True,
        "from_checkpoint": start,
        "changes": changes.model_dump(exclude_none=True),
        "assumed": assume,
        "would_do": world.would_do,
        "steps": snapshot.values.get("steps", []),
        "original": before,
        "rehearsal": after,
        "differs": sorted(name for name in before if before[name] != after[name] and name != "cost"),
    }
    await runner.store.put_rehearsal(rehearsal_id, ticket_id, who, content)
    return {"id": rehearsal_id, **content}


def result_of(snapshot: StateSnapshot) -> dict[str, Any]:
    values = snapshot.values
    decision = values.get("decision") or {}
    result = values.get("result") or {}
    return {
        "status": status_of(snapshot),
        "situation": values.get("situation"),
        "needs_approval": decision.get("needs_approval", False),
        "proposed_cents": (decision.get("action") or {}).get("amount_cents", 0),
        "refunded_cents": result.get("amount_cents", 0),
        "reply": values.get("reply"),
        "cost": cost_of(values.get("steps", [])),
    }

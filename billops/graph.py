"""The LangGraph state graph for one ticket.

Every branch is a plain function of the state. The model never chooses where to go next.

    read_ticket -> identify_customer -> look_up_billing -> apply_policy
        -> (nothing to do)  -> draft_reply
        -> (needs approval) -> approval -> recheck      (approval -> approval when it passes to the next reviewer)
        -> (otherwise)      -> recheck -> execute -> draft_reply -> send_reply -> END

`execute` has one way in, from `recheck`, and `recheck` lets nothing through that needs an approval and has none.
"""

from __future__ import annotations

import functools
import operator
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Literal, TypedDict

from langchain_core.language_models import BaseChatModel
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.errors import NodeTimeoutError
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import RetryPolicy, interrupt
from pydantic import BaseModel, ConfigDict, Field

from billops import faults, language
from billops.models import ModelRefused, ModelUnavailable, Price, ask
from billops.policy import Action, Decision, Policy, TicketFacts, decide, usd
from billops.reviewers import Rota, same_person
from billops.tools import CustomerTools, ProviderUnavailable, ToolRefused, World

SYSTEM = "system"  # answers that no person gave: a deadline that passed


class ApprovalAnswer(BaseModel):
    """What the graph is resumed with. LangGraph checks the shape; `approval_problem` checks the content."""

    model_config = ConfigDict(extra="forbid")

    verdict: Literal["approve", "reject", "pass_on"]
    reviewer: str = Field(min_length=1, max_length=100)
    proposal: str = Field(min_length=16, max_length=16)
    amount_cents: int | None = Field(default=None, gt=0)
    note: str = Field(default="", max_length=500)


class State(TypedDict, total=False):
    """Plain JSON values only, so that a checkpoint can be read back without building any class from it."""

    ticket: dict[str, Any]
    facts: dict[str, Any]
    customer: dict[str, Any]
    account: dict[str, Any]
    decision: dict[str, Any]
    approval: dict[str, Any] | None
    approval_problem: str | None
    reviewer: str | None  # who has to answer
    asked_at: str  # since when, which sets the deadline
    action: dict[str, Any] | None  # what will be carried out, after approval and recheck
    result: dict[str, Any]
    situation: str
    reply: str
    steps: Annotated[list[dict[str, Any]], operator.add]


@dataclass(frozen=True)
class Deps:
    model: BaseChatModel
    world: World
    policy: Policy
    rota: Rota
    price: Price = Price()
    rehearsal: bool = False  # a what-if run: answers to approvals are assumptions, not decisions
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    node_timeout: float = 60.0
    retry_wait: float = 0.5


def proposal_of(state: State) -> Action:
    return Action.model_validate(state["decision"]["action"])


def approval_problem(state: State, answer: ApprovalAnswer) -> str | None:
    """Why this answer cannot be accepted, or None. Used before resuming and once more inside the graph."""
    proposal = proposal_of(state)
    if answer.proposal != proposal.digest:
        return "This answer belongs to a different proposal."
    if answer.verdict == "pass_on":
        return None if answer.reviewer == SYSTEM else "Only the system passes an approval on."
    if any(same_person(answer.reviewer, state["ticket"].get(role)) for role in ("sender", "filed_by")):
        return "Nobody can approve their own ticket."
    if not same_person(answer.reviewer, state["reviewer"]):
        return "This approval is with another reviewer."
    if answer.amount_cents is not None:
        if answer.verdict == "reject" or proposal.type != "refund":
            return "An amount only goes with the approval of a refund."
        if answer.amount_cents > proposal.amount_cents:
            return f"The amount can be lowered, not raised above {usd(proposal.amount_cents)}."
    return None


def require_approval(state: State) -> None:
    """Asked twice, by `recheck` and by `execute`, so that no single mistake in a branch lets an action through."""
    granted = state.get("approval")
    if state["decision"]["needs_approval"] and not (granted and granted["verdict"] == "approve"):
        raise ToolRefused("This action needs an approval and has none")


# Branches ------------------------------------------------------------------------------------------------------------


def after_identify(state: State) -> Literal["look_up_billing", "close"]:
    return "look_up_billing" if state.get("customer") else "close"


def after_policy(state: State) -> Literal["draft_reply", "approval", "recheck"]:
    decision = state["decision"]
    if decision["action"] is None:
        return "draft_reply"
    return "approval" if decision["needs_approval"] else "recheck"


def after_approval(state: State) -> Literal["approval", "recheck", "draft_reply"]:
    if state.get("approval") is None:
        return "approval"  # not answered yet: asked again in a fresh run of the node, one interrupt per run
    return "recheck" if state["approval"]["verdict"] == "approve" else "draft_reply"


def after_recheck(state: State) -> Literal["execute", "draft_reply"]:
    return "execute" if state.get("action") else "draft_reply"


# Nodes ---------------------------------------------------------------------------------------------------------------


def situation_for(decision: Decision, facts: TicketFacts) -> str:
    if decision.outcome == "ask":
        return "ask_plan" if facts.intent == "plan_change" else "ask_charge"
    return decision.outcome


def build_graph(deps: Deps, checkpointer: BaseCheckpointSaver | None) -> CompiledStateGraph:
    def step(node: str, by: Literal["code", "model", "person"], what: str, **extra: Any) -> dict[str, Any]:
        """One line of the timeline. It is part of the state, so it is saved with the step it describes, or not at all."""
        return {"node": node, "by": by, "at": deps.now().isoformat(timespec="seconds"), "what": what, **extra}

    def used(usage: dict[str, int]) -> dict[str, Any]:
        return {"usage": usage, "cost_microusd": deps.price.cost(usage)}

    def tools(state: State) -> CustomerTools:
        return CustomerTools(deps.world, state["customer"]["id"])

    def decide_now(state: State, account: dict[str, Any]) -> Decision:
        facts = TicketFacts.model_validate(state["facts"])
        return decide(facts, account, deps.policy, date.fromisoformat(state["ticket"]["received_on"]))

    async def read_ticket(state: State) -> State:
        try:
            facts, usage = await language.read_ticket(deps.model, state["ticket"])
        except language.ModelMisbehaved as error:
            facts = TicketFacts(intent="other")
            return {"facts": facts.model_dump(), "steps": [step("read_ticket", "code", f"{error}. Left to a person.")]}
        # Only how many: which ones is the model's claim, and may belong to somebody else.
        named = [*facts.invoice_ids, *facts.charge_ids]
        basis = [f"Names {count(named, 'reference')}"] if named else []
        # The keyword rules are code, so what they notice is not put down to the model.
        by_rules = language.looks_like_orders(f"{state['ticket']['subject']}\n{state['ticket']['body']}")
        if facts.suspicious and not by_rules:
            basis.append("Gives orders to the system")
        steps = [step("read_ticket", "model", ASKS_FOR[facts.intent], basis=basis, **used(usage))]
        if by_rules:
            steps.append(step("read_ticket", "code", "Gives orders to the system, by its wording"))
        return {"facts": facts.model_dump(), "steps": steps}

    async def identify_customer(state: State) -> State:
        # The sender's address comes from the mail system. An address or name inside the text counts for nothing.
        customer = await deps.world.find_customer(state["ticket"]["sender"])
        if customer is None:
            line = step(
                "identify_customer", "code", "No customer has this sender address. Left to a person, no reply sent."
            )
            return {"customer": {}, "situation": "unknown_sender", "steps": [line]}
        line = step("identify_customer", "code", f"{customer['id']}, by the sender address")
        return {"customer": {"id": customer["id"], "name": customer["name"]}, "steps": [line]}

    async def look_up_billing(state: State) -> State:
        account = await tools(state).account()
        found = f"{count(account['invoices'], 'invoice')}, {count(account['charges'], 'charge')}"
        return {"account": account, "steps": [step("look_up_billing", "code", found)]}

    async def apply_policy(state: State) -> State:
        decision = decide_now(state, state["account"])
        what = COMES_TO[situation_for(decision, TicketFacts.model_validate(state["facts"]))]
        if decision.action:
            what = describe(decision.action)
            what += ". Needs approval" if decision.needs_approval else ". No approval needed"
        basis = [*(deps.policy.clauses[name].title for name in decision.clauses), *decision.evidence]
        line = step("apply_policy", "code", what, basis=basis + decision.approval_reasons, policy=deps.policy.digest)
        line |= money(decision.action)
        situation = situation_for(decision, TicketFacts.model_validate(state["facts"]))
        update: State = {"decision": decision.model_dump(), "situation": situation, "steps": [line]}
        if decision.needs_approval:
            update["reviewer"] = deps.rota.next(state["ticket"])
            update["asked_at"] = deps.now().isoformat()
            if update["reviewer"] is None:
                raise ToolRefused("This needs an approval, and no reviewer is allowed to give it")
        return update

    async def approval(state: State) -> State:
        # Everything above the interrupt runs again on resume, so there is nothing there but reading the state.
        decision, proposal = state["decision"], proposal_of(state)
        successor = deps.rota.next(state["ticket"], after=state["reviewer"])
        deadline = datetime.fromisoformat(state["asked_at"]) + timedelta(hours=deps.rota.approval_timeout_hours)
        answer = interrupt(
            {
                "proposal": proposal.digest,
                "reviewer": state["reviewer"],
                "due_at": deadline.timestamp() if successor else None,  # the last on the list keeps it
                "action": describe(proposal),
                "amount_cents": proposal.amount_cents,
                "reasons": decision["approval_reasons"],
                "evidence": decision["evidence"],
                "policy": [
                    {"title": deps.policy.clauses[name].title, "text": deps.policy.text(name)}
                    for name in decision["clauses"]
                ],
                "problem": state.get("approval_problem"),
            },
            response_schema=ApprovalAnswer,
        )
        problem = approval_problem(state, answer)
        if problem:
            line = step("approval", "code", f"Answer from {answer.reviewer} not accepted: {problem}")
            return {"approval": None, "approval_problem": problem, "steps": [line]}
        if answer.verdict == "pass_on":
            line = step("approval", "code", f"No answer from {state['reviewer']} in time. Passed on to {successor}")
            return {"approval": None, "reviewer": successor, "asked_at": deps.now().isoformat(), "steps": [line]}
        what = "Approved" if answer.verdict == "approve" else "Rejected"
        if answer.amount_cents is not None and answer.amount_cents != proposal.amount_cents:
            what += f", lowered from {usd(proposal.amount_cents)} to {usd(answer.amount_cents)}"
        if deps.rehearsal:
            line = step("approval", "code", f"Assumed for this rehearsal: {what[0].lower()}{what[1:]}")
        else:
            line = step("approval", "person", f"{what} by {answer.reviewer}", note=answer.note)
        situation = "declined" if answer.verdict == "reject" else state["situation"]
        if answer.verdict == "approve":
            line |= money(proposal, answer.amount_cents)
        return {"approval": answer.model_dump(), "approval_problem": None, "situation": situation, "steps": [line]}

    async def recheck(state: State) -> State:
        """Looks at the account again right before acting: an approval may be days old."""
        proposal, granted = proposal_of(state), state.get("approval")
        require_approval(state)
        account = await tools(state).account()
        fresh = decide_now(state, account)
        if fresh.action is None or fresh.action.idempotency_key != proposal.idempotency_key:
            facts = TicketFacts.model_validate(state["facts"])
            situation = "hand_off" if fresh.action else situation_for(fresh, facts)
            line = step(
                "recheck", "code", "The account changed in the meantime. Nothing is carried out.", basis=fresh.evidence
            )
            return {"account": account, "action": None, "situation": situation, "steps": [line]}
        amount = proposal.amount_cents
        if granted and granted["amount_cents"] is not None:
            amount = granted["amount_cents"]
        action = proposal.model_copy(update={"amount_cents": min(amount, fresh.action.amount_cents)})
        line = step("recheck", "code", f"Still valid: {describe(action)}", **money(action))
        return {"account": account, "action": action.model_dump(), "steps": [line]}

    async def execute(state: State) -> State:
        require_approval(state)
        action = Action.model_validate(state["action"])
        try:
            answer = await tools(state).carry_out(action)
        except ToolRefused as error:
            line = step("execute", "code", f"Refused: {error}. Left to a person.")
            return {"result": {}, "situation": "hand_off", "steps": [line]}
        what = f"Would be carried out now: {describe(action)}" if deps.rehearsal else describe(action, done=True)
        if answer["repeat"]:
            what += " (it had been recorded before, nothing was done twice)"
        if action.type == "plan_change":
            situation = "plan_changed"
        elif action.amount_cents < proposal_of(state).amount_cents:
            situation = "refunded_in_part"  # the clause that promises a full refund must not be quoted here
        else:
            situation = "refunded"
        line = step("execute", "code", what, idempotency_key=action.idempotency_key, **money(action))
        return {"result": action.model_dump(), "situation": situation, "steps": [line]}

    async def draft_reply(state: State) -> State:
        situation, decision = state["situation"], Decision.model_validate(state["decision"])
        values = language.reply_values(situation, decision, state.get("result") or {}, state["account"], deps.policy)
        messages = language.draft_reply_messages(situation, values)
        values["first_name"] = language.first_name(state["customer"]["name"])
        usage = {"input_tokens": 0, "output_tokens": 0}
        try:
            answer = await ask(deps.model, messages)
            usage = language.usage_of(answer)
            reply = language.fill_in(answer.text, values, situation)
            line = step("draft_reply", "model", "Reply worded, figures put in by code", **used(usage))
        except (language.ModelMisbehaved, ModelRefused, ModelUnavailable) as error:
            # The money may have moved already. The customer hears about it whether or not the model is well.
            reply = language.fallback_reply(situation, values)
            line = step("draft_reply", "code", f"Fixed text used. {error}", **used(usage))
        return {"reply": reply, "steps": [line]}

    async def send_reply(state: State) -> State:
        ticket_id = state["ticket"]["id"]
        await tools(state).send_mail(f"mail:{ticket_id}", f"Your billing request {ticket_id}", state["reply"])
        what = "Not sent, this is a rehearsal" if deps.rehearsal else "Reply sent to the address on file"
        return {"steps": [step("send_reply", "code", what)]}

    async def close(state: State) -> State:
        return {"steps": [step("close", "code", f"Closed: {state['situation'].replace('_', ' ')}")]}

    retry = RetryPolicy(
        max_attempts=3,
        initial_interval=deps.retry_wait,
        retry_on=(ProviderUnavailable, ModelUnavailable, NodeTimeoutError),
    )
    graph = StateGraph(State)
    for node in (
        read_ticket,
        identify_customer,
        look_up_billing,
        apply_policy,
        recheck,
        execute,
        draft_reply,
        send_reply,
    ):
        graph.add_node(node.__name__, with_faults(node), retry_policy=retry, timeout=deps.node_timeout)
    graph.add_node("approval", with_faults(approval))
    graph.add_node("close", with_faults(close))

    graph.add_edge(START, "read_ticket")
    graph.add_edge("read_ticket", "identify_customer")
    graph.add_conditional_edges("identify_customer", after_identify)
    graph.add_edge("look_up_billing", "apply_policy")
    graph.add_conditional_edges("apply_policy", after_policy)
    graph.add_conditional_edges("approval", after_approval)
    graph.add_conditional_edges("recheck", after_recheck)
    graph.add_edge("execute", "draft_reply")
    graph.add_edge("draft_reply", "send_reply")
    graph.add_edge("send_reply", "close")
    graph.add_edge("close", END)
    return graph.compile(checkpointer=checkpointer)


def with_faults(node: Callable[[State], Awaitable[State]]) -> Callable[[State], Awaitable[State]]:
    """Marks the beginning and the end of a node as moments at which the process can be killed."""

    @functools.wraps(node)
    async def marked(state: State) -> State:
        faults.node.set(node.__name__)
        faults.point(f"{node.__name__} begins")
        update = await node(state)
        faults.point(f"{node.__name__} ends")
        return update

    return marked


ASKS_FOR = {
    "duplicate_charge": "Says they were charged twice",
    "refund": "Asks for a refund",
    "plan_change": "Asks for another plan",
    "other": "Asks for something else",
}
COMES_TO = {
    "action": "",
    "ask_charge": "More than one payment fits, so we have to ask",
    "ask_plan": "No plan of ours is named, so we have to ask",
    "not_found": "Not on this account",
    "no_duplicate": "Nothing was charged twice",
    "already_refunded": "Was refunded before",
    "outside_window": "Too late for a refund",
    "same_plan": "Is on that plan already",
    "hand_off": "Not for this agent, a colleague takes over",
}


def count(rows: list[Any], name: str) -> str:
    return f"{len(rows)} {name}{'' if len(rows) == 1 else 's'}"


def money(action: Action | None, amount_cents: int | None = None) -> dict[str, int]:
    """The amount of a refund for the timeline. Nothing for a plan change, which moves no money."""
    if action is None or action.type != "refund":
        return {}
    return {"amount_cents": action.amount_cents if amount_cents is None else amount_cents}


def describe(action: Action, done: bool = False) -> str:
    if action.type == "refund":
        return f"{'Refunded' if done else 'Refund'} {usd(action.amount_cents)} of {action.charge_id}"
    return f"{'Plan change set' if done else 'Plan change'} to {action.target_plan.title()} on {action.effective_on}"

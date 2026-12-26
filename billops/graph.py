"""The LangGraph state graph for one ticket.

Every branch is a plain function of the state. The model never chooses where to go next.

    read_ticket -> identify_customer -> look_up_billing -> apply_policy
        -> (nothing to do)  -> draft_reply
        -> (needs approval) -> approval -> recheck      (approval -> approval when it passes to the next reviewer)
        -> (otherwise)      -> recheck -> execute -> draft_reply -> send_reply
        -> (the reply asks the customer something) -> await_customer -> read_answer -> look_up_billing -> ...
        -> (otherwise)      -> close -> END

`execute` has one way in, from `recheck`. Both refuse an action that needs an approval and has none for exactly this
proposal, and `execute` refuses a second action for the same ticket.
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


class CustomerAnswer(BaseModel):
    """What the graph is resumed with when it waits for the customer: their answer, or word that none came."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["answer", "none"]
    id: str = Field(default="", max_length=80)
    received_on: str = Field(default="", max_length=10)
    body: str = Field(default="", max_length=10_000)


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
    asked_at: str  # since when the reviewer, or the customer, has been asked; sets the deadline
    action: dict[str, Any] | None  # what will be carried out, after approval and recheck
    result: dict[str, Any]
    situation: str
    reply: str
    mails: int  # replies sent so far
    passed_on: bool  # the ticket asked for something else as well, and a colleague has that part
    asked: dict[str, Any] | None  # what the last reply asked the customer, if anything
    answers: Annotated[list[dict[str, Any]], operator.add]  # what the customer answered, each with its question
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
    if not state["decision"]["needs_approval"]:
        return
    granted = state.get("approval") or {}
    # An approval is good for the proposal it names and for no other, however it got into the state.
    if granted.get("verdict") != "approve" or granted.get("proposal") != proposal_of(state).digest:
        raise ToolRefused("This action needs an approval and has none")


ASKING = {
    "ask_charge": "Which payment do you mean?",
    "ask_plan": "Which plan would you like?",
    "not_found": "That reference is not on your account. Which one do you mean?",
}


def question_of(state: State, policy: Policy) -> dict[str, Any] | None:
    """What the reply asks the customer, with the options it offers. None if it asks nothing we wait for."""
    situation = state["situation"]
    if situation not in ASKING or len(state.get("answers", [])) >= policy.questions_at_most:
        return None
    options = {"ask_charge": state["decision"]["evidence"], "ask_plan": [plan.title() for plan in policy.plans]}
    return {"question": ASKING[situation], "options": options.get(situation, [])}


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


def after_send(state: State) -> Literal["await_customer", "close"]:
    return "await_customer" if state.get("asked") else "close"


def after_wait(state: State) -> Literal["read_answer", "close"]:
    return "close" if state["situation"] == "no_answer" else "read_answer"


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

    def settled(situation: str, state: State) -> str:
        """After enough questions, the next thing that is unclear goes to a colleague, not back to the customer."""
        if situation in ASKING and len(state.get("answers", [])) >= deps.policy.questions_at_most:
            return "hand_off"
        return situation

    def reading(node: str, facts: TicketFacts, usage: dict[str, int], written: str, new: bool) -> list[dict[str, Any]]:
        """The timeline entries for something the model read. `new`: the model marked it suspicious just now."""
        # Only how many: which ones is the model's claim, and may belong to somebody else.
        named = [*facts.invoice_ids, *facts.charge_ids]
        basis = [f"Names {count(named, 'reference')}"] if named else []
        if facts.paid_on:
            basis.append(f"Says when it was paid: {', '.join(facts.paid_on)}")
        if facts.also_asks and facts.intent != "other":
            basis.append("Asks for something else as well")
        # The keyword rules are code, so what they notice is not put down to the model.
        by_rules = language.looks_like_orders(written)
        if new and not by_rules:
            basis.append("Gives orders to the system")
        steps = [step(node, "model", ASKS_FOR[facts.intent], basis=basis, **used(usage))]
        if by_rules:
            steps.append(step(node, "code", "Gives orders to the system, by its wording"))
        return steps

    async def read_ticket(state: State) -> State:
        try:
            facts, usage = await language.read_ticket(deps.model, state["ticket"])
        except language.ModelMisbehaved as error:
            facts = TicketFacts(intent="other")
            return {"facts": facts.model_dump(), "steps": [step("read_ticket", "code", f"{error}. Left to a person.")]}
        steps = reading("read_ticket", facts, usage, language.customer_text(state["ticket"]), facts.suspicious)
        return {"facts": facts.model_dump(), "steps": steps}

    async def read_answer(state: State) -> State:
        earlier = TicketFacts.model_validate(state["facts"])
        try:
            facts, usage = await language.read_answer(deps.model, state["ticket"], state["answers"])
        except language.ModelMisbehaved as error:
            facts = TicketFacts(intent="other", suspicious=earlier.suspicious)
            line = step("read_answer", "code", f"{error}. Left to a person.")
            return {"facts": facts.model_dump(), "asked": None, "steps": [line]}
        new = facts.suspicious and not earlier.suspicious
        # Once a ticket has tried to give orders, no later message makes it trustworthy again.
        facts = facts.model_copy(update={"suspicious": facts.suspicious or earlier.suspicious})
        steps = reading("read_answer", facts, usage, state["answers"][-1]["body"], new)
        return {"facts": facts.model_dump(), "asked": None, "steps": steps}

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
        situation = settled(situation_for(decision, TicketFacts.model_validate(state["facts"])), state)
        what = COMES_TO[situation]
        if situation == "hand_off" and decision.outcome != "hand_off":
            what = "Still unclear after our questions, a colleague takes over"
        if decision.action:
            what = describe(decision.action)
            what += ". Needs approval" if decision.needs_approval else ". No approval needed"
        basis = [*(deps.policy.clauses[name].title for name in decision.clauses), *decision.evidence]
        line = step("apply_policy", "code", what, basis=basis + decision.approval_reasons, policy=deps.policy.digest)
        line |= money(decision.action)
        update: State = {"decision": decision.model_dump(), "situation": situation, "steps": [line]}
        # A new decision starts clean. Whatever was approved or prepared before was for another proposal.
        update |= {"approval": None, "approval_problem": None, "action": None}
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
                "kind": "approval",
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
            situation = "hand_off" if fresh.action else settled(situation_for(fresh, facts), state)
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
        if state.get("result"):
            raise ToolRefused("This ticket has carried out its action already")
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
        # One ticket carries out one thing. What else it asks for must not be lost, and the customer hears where it went.
        if state["facts"].get("also_asks") and situation != "hand_off" and not state.get("passed_on"):
            rest = step("draft_reply", "code", "The rest of the ticket goes to a colleague, and the reply says so")
            return {"reply": language.with_the_rest(reply), "passed_on": True, "steps": [line, rest]}
        return {"reply": reply, "steps": [line]}

    async def send_reply(state: State) -> State:
        ticket_id, number = state["ticket"]["id"], state.get("mails", 0) + 1
        await tools(state).send_mail(f"mail:{ticket_id}:{number}", f"Your billing request {ticket_id}", state["reply"])
        what = "Not sent, this is a rehearsal" if deps.rehearsal else "Reply sent to the address on file"
        update: State = {
            "mails": number,
            "asked": question_of(state, deps.policy),
            "steps": [step("send_reply", "code", what)],
        }
        if update["asked"]:
            update["asked_at"] = deps.now().isoformat()
        return update

    async def await_customer(state: State) -> State:
        # Everything above the interrupt runs again on resume, so there is nothing there but reading the state.
        days = deps.policy.answer_wait_days
        deadline = datetime.fromisoformat(state["asked_at"]) + timedelta(days=days)
        answer = interrupt(
            {"kind": "answer", "due_at": deadline.timestamp(), "asked": state["asked"], "wait_days": days},
            response_schema=CustomerAnswer,
        )
        if answer.kind == "none":
            line = step("await_customer", "code", f"No answer from the customer in {days} days")
            return {"situation": "no_answer", "asked": None, "steps": [line]}
        # What they wrote stays out of the timeline: it is their claim, and may name what is not theirs.
        entry = {"id": answer.id, "received_on": answer.received_on, "body": answer.body, "asked": state["asked"]}
        return {"answers": [entry], "steps": [step("await_customer", "code", "The customer answered")]}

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
        read_answer,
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
    graph.add_node("await_customer", with_faults(await_customer))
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
    graph.add_conditional_edges("send_reply", after_send)
    graph.add_conditional_edges("await_customer", after_wait)
    graph.add_edge("read_answer", "look_up_billing")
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

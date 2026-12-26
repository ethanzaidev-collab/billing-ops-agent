"""Takes tickets in, works on them, hands in answers and picks up what a dead worker left behind.

One ticket is one LangGraph thread, however many questions and answers it takes. Whoever moves a thread forward holds the lease on its ticket, so no two processes
ever run the same graph at the same time. An answer to an approval is stored first and applied by a worker afterwards:
the first answer wins, and it survives a crash in between.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date, timedelta
from typing import Any, Literal

import httpx
from langgraph.errors import NodeTimeoutError
from langgraph.types import Command, StateSnapshot
from pydantic import BaseModel, ConfigDict, Field, field_validator

from billops import faults
from billops.clock import Clock
from billops.graph import SYSTEM, ApprovalAnswer, CustomerAnswer, Deps, approval_problem, build_graph
from billops.models import ModelRefused, ModelUnavailable, Price, make_model
from billops.policy import Policy
from billops.reviewers import Rota, new_token, same_person, token_hash
from billops.settings import DEFAULT_MODELS, Settings
from billops.store import Claim, Store, open_store, ticket_thread
from billops.tools import ProviderUnavailable, ToolRefused, World

Status = Literal["new", "stopped", "waiting", "asked", "done"]  # waiting: for a reviewer; asked: for the customer
TEMPORARY = (ProviderUnavailable, ModelUnavailable, NodeTimeoutError)
MAX_FAILURES = 5


class Ticket(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[A-Za-z0-9-]{1,40}$")
    sender: str = Field(min_length=3, max_length=200)
    received_on: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    subject: str = Field(max_length=300)
    body: str = Field(max_length=10_000)
    filed_by: str | None = Field(default=None, max_length=200)  # a colleague who entered it for the customer

    @field_validator("received_on")
    @classmethod
    def real_day(cls, day: str) -> str:
        date.fromisoformat(day)
        return day

    @field_validator("sender", "subject", "body", "filed_by")
    @classmethod
    def without_nul(cls, text: str | None) -> str | None:
        return text.replace("\x00", "") if text else text  # PostgreSQL cannot store it


class Answer(BaseModel):
    """What the customer wrote back to a question of ours. The mail system says which ticket it belongs to."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[A-Za-z0-9-]{1,40}$")
    sender: str = Field(min_length=3, max_length=200)
    received_on: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    body: str = Field(max_length=10_000)

    @field_validator("received_on")
    @classmethod
    def real_day(cls, day: str) -> str:
        date.fromisoformat(day)
        return day

    @field_validator("sender", "body")
    @classmethod
    def without_nul(cls, text: str) -> str:
        return text.replace("\x00", "")


class NotAccepted(Exception):
    """The request is refused and nothing has changed."""


class NotFound(NotAccepted):
    pass


class LeaseLost(Exception):
    """This worker was silent for too long, and the ticket belongs to somebody else now."""


class Runner:
    def __init__(
        self,
        deps: Deps,
        store: Store,
        clock: Clock,
        lease_seconds: float = 30,
        demo_clock: bool = False,
        model_name: str = DEFAULT_MODELS["offline"],
    ):
        self.deps = replace(deps, now=clock.now)
        self.store = store
        self.clock = clock
        self.lease_seconds = lease_seconds
        self.demo_clock = demo_clock
        self.model_name = model_name
        self.graph = build_graph(self.deps, store.checkpointer)

    # Looking ---------------------------------------------------------------------------------------------------------

    @staticmethod
    def config(ticket_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": ticket_thread(ticket_id)}}

    async def snapshot(self, ticket_id: str) -> StateSnapshot:
        return await self.graph.aget_state(self.config(ticket_id))

    async def status(self, ticket_id: str) -> Status:
        return status_of(await self.snapshot(ticket_id))

    async def known(self, ticket_id: str) -> dict[str, Any]:
        ticket = await self.store.ticket(ticket_id)
        if ticket is None:
            raise NotFound(f"There is no ticket {ticket_id}")
        return ticket

    # Taking in -------------------------------------------------------------------------------------------------------

    async def accept(self, ticket: Ticket) -> bool:
        """Safe to repeat: a ticket id is accepted once, and only with one content. True if it is new."""
        content = json.dumps(ticket.model_dump(), sort_keys=True)
        new = await self.store.add_ticket(ticket.id, content, ticket.sender.strip().lower())
        if not new and (await self.known(ticket.id))["content"] != content:
            raise NotAccepted(f"Ticket {ticket.id} exists with a different content")
        faults.point("ticket accepted")
        return new

    async def submit(self, ticket: Ticket) -> Status:
        await self.accept(ticket)
        await self.work_on_one(ticket.id)
        return await self.status(ticket.id)

    # Working ---------------------------------------------------------------------------------------------------------

    async def read_clock(self) -> None:
        if self.demo_clock:
            self.clock.offset = timedelta(seconds=float(await self.store.setting("clock_offset_seconds", "0")))

    async def _claim(self, ticket_id: str | None = None) -> Claim | None:
        await self.read_clock()
        return await self.store.claim(self.lease_seconds, self.clock.now().timestamp(), ticket_id)

    async def work_on_one(self, ticket_id: str | None = None) -> bool:
        """Takes one ticket and brings it as far as it goes. False if there is nothing to do right now."""
        claim = await self._claim(ticket_id)
        if claim is None:
            return False
        faults.point("ticket claimed")
        try:
            snapshot = await self._while_leased(claim, self._advance(claim.ticket_id))
        except LeaseLost:
            return True  # not ours any more: hands off, whoever has it carries on
        except TEMPORARY as error:
            failures = (await self.known(claim.ticket_id))["failures"] + 1
            wait = self.deps.retry_wait * 2**failures if failures < MAX_FAILURES else None
            await self.store.give_up(claim, _describe(error), wait)
        except (ToolRefused, ModelRefused) as error:
            await self.store.give_up(claim, _describe(error), None)
        except Exception as error:  # a bug must cost one ticket, not the worker
            await self.store.give_up(claim, _describe(error), None)
        else:
            question = snapshot.interrupts[0] if snapshot.interrupts else None
            due_at = question.value["due_at"] if question else None
            faults.point("ticket worked on")
            await self.store.settle_answers(claim.ticket_id, question.id if question else "")
            await self.store.release(claim, summary_of(snapshot), due_at)
            faults.point("ticket put down")
        return True

    async def _while_leased(self, claim: Claim, work: Coroutine[Any, Any, StateSnapshot]) -> StateSnapshot:
        """Runs `work` and keeps renewing the lease. If that fails, the work is stopped at once."""

        async def keep_lease() -> None:
            while await self.store.renew(claim, self.lease_seconds):
                await asyncio.sleep(self.lease_seconds / 3)

        job, keeper = asyncio.ensure_future(work), asyncio.ensure_future(keep_lease())
        try:
            await asyncio.wait({job, keeper}, return_when=asyncio.FIRST_COMPLETED)
            if job.done():
                return job.result()
            raise LeaseLost(claim.ticket_id)
        finally:
            for task in (job, keeper):
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

    async def _advance(self, ticket_id: str) -> StateSnapshot:
        """From the last checkpoint to the end, or to a question nobody has answered yet."""
        content = json.loads((await self.known(ticket_id))["content"])
        while True:
            snapshot = await self.snapshot(ticket_id)
            status = status_of(snapshot)
            step: Any
            if status == "done":
                return snapshot
            if status in ("waiting", "asked"):
                answer = await self._answer_to(ticket_id, snapshot)
                if answer is None:
                    return snapshot
                step = Command(resume={snapshot.interrupts[0].id: answer})
            else:
                step = {"ticket": content} if status == "new" else None
            await self.graph.ainvoke(step, self.config(ticket_id), durability="sync")

    async def _answer_to(self, ticket_id: str, snapshot: StateSnapshot) -> dict[str, Any] | None:
        question = snapshot.interrupts[0]
        due_at = question.value["due_at"]
        if due_at is not None and due_at <= self.clock.now().timestamp():
            # Goes through the same door as a person's answer. If theirs was first, theirs counts.
            if question.value["kind"] == "answer":
                silence: BaseModel = CustomerAnswer(kind="none")
            else:
                silence = ApprovalAnswer(verdict="pass_on", reviewer=SYSTEM, proposal=question.value["proposal"])
            await self.store.put_answer(ticket_id, question.id, silence.model_dump())
        return await self.store.answer(ticket_id, question.id)

    async def drain(self) -> int:
        """Works until nothing is ready, waiting for other workers' leases and for retries. Returns the number of turns."""
        turns = 0
        while True:
            if await self.work_on_one():
                turns += 1
            elif await self.store.busy(self.clock.now().timestamp()):
                await asyncio.sleep(0.05)
            else:
                return turns

    async def work(self, stop: asyncio.Event, at_once: int = 4, idle_wait: float = 0.5) -> None:
        """A worker: up to `at_once` tickets at a time, until `stop` is set. Turns that have begun are finished."""

        async def hand() -> None:
            while not stop.is_set():
                if not await self.work_on_one():
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(stop.wait(), idle_wait)

        async with asyncio.TaskGroup() as hands:
            for _ in range(at_once):
                hands.create_task(hand())

    # Deciding --------------------------------------------------------------------------------------------------------

    async def decide(
        self,
        ticket_id: str,
        reviewer: str,
        verdict: Literal["approve", "reject"],
        proposal: str,
        amount_cents: int | None = None,
        note: str = "",
    ) -> None:
        """Hands in a reviewer's answer. `reviewer` is who signed in, never what a request claims.

        A finished ticket has to be refused here: LangGraph would accept a second resume without a word.
        """
        await self.known(ticket_id)
        snapshot = await self.snapshot(ticket_id)
        if status_of(snapshot) != "waiting":
            raise NotAccepted(f"Ticket {ticket_id} is not waiting for an approval")
        answer = ApprovalAnswer(
            verdict=verdict, reviewer=reviewer, proposal=proposal, amount_cents=amount_cents, note=note
        )
        problem = approval_problem(snapshot.values, answer)
        if problem is None and not await self.store.put_answer(
            ticket_id, snapshot.interrupts[0].id, answer.model_dump()
        ):
            problem = "This approval was answered already."
        if problem:
            await self.store.log(ticket_id, reviewer, f"Tried to {verdict}, not accepted: {problem}")
            raise NotAccepted(problem)
        faults.point("answer stored")
        await self.store.signal(ticket_id)
        faults.point("answer announced")

    async def answer(self, ticket_id: str, answer: Answer) -> bool:
        """Hands in the customer's answer to our question. Safe to repeat. True if it is new."""
        row = await self.known(ticket_id)
        if not same_person(answer.sender, row["sender"]):
            await self.store.log(ticket_id, "mail", "An answer from another address was refused")
            raise NotAccepted("Only the sender of a ticket can answer for it")
        snapshot = await self.snapshot(ticket_id)
        if status_of(snapshot) != "asked":
            if any(
                entry["id"] == answer.id and entry["body"] == answer.body
                for entry in snapshot.values.get("answers", [])
            ):
                return False  # the same mail, delivered once more
            raise NotAccepted(f"Ticket {ticket_id} is not waiting for an answer from the customer")
        question = snapshot.interrupts[0]
        content = CustomerAnswer(kind="answer", id=answer.id, received_on=answer.received_on, body=answer.body)
        new = await self.store.put_answer(ticket_id, question.id, content.model_dump())
        if not new and await self.store.answer(ticket_id, question.id) != content.model_dump():
            raise NotAccepted("This question was answered already")
        faults.point("answer stored")
        await self.store.signal(ticket_id)
        faults.point("answer announced")
        return new

    async def retry(self, ticket_id: str, who: str) -> None:
        await self.known(ticket_id)
        if not await self.store.revive(ticket_id):
            raise NotAccepted(f"Ticket {ticket_id} is not on the list of failed tickets")
        await self.store.log(ticket_id, who, "Asked for another try")

    # People ----------------------------------------------------------------------------------------------------------

    async def issue_token(self, person: str, role: Literal["reviewer", "intake"] = "reviewer") -> str:
        person = person.strip().lower()
        if role == "reviewer" and person not in self.deps.rota.reviewers:
            raise NotAccepted(f"{person} is not in config/reviewers.yml")
        token, hashed = new_token()
        await self.store.add_token(hashed, person, role)
        return token

    async def who_is(self, token: str) -> dict[str, Any] | None:
        person = await self.store.person(token_hash(token))
        if person and person["role"] == "reviewer" and person["person"] not in self.deps.rota.reviewers:
            return None  # taken off the list: the token is worth nothing from that moment
        return person

    # Forgetting ------------------------------------------------------------------------------------------------------

    async def forget(self, email: str, patience: float = 10) -> int:
        """Erases every ticket of one customer with all that was derived from it. Returns how many there were."""
        found = [ticket["id"] for ticket in await self.store.tickets() if same_person(ticket["sender"], email)]
        for ticket_id in found:
            deadline = asyncio.get_running_loop().time() + patience
            while not (claim := await self.store.claim_to_erase(ticket_id, self.lease_seconds)):
                if asyncio.get_running_loop().time() > deadline:
                    raise NotAccepted(f"Ticket {ticket_id} is being worked on. Nothing after it was erased; try again.")
                await asyncio.sleep(0.05)
            await self.store.erase(claim)
        await self.store.compact()
        return len(found)


def status_of(snapshot: StateSnapshot) -> Status:
    if snapshot.created_at is None:
        return "new"
    if snapshot.interrupts:
        return "asked" if snapshot.interrupts[0].value["kind"] == "answer" else "waiting"
    # Not `snapshot.next`: that is empty already when the last node has run and its result is saved but not yet part of
    # a checkpoint. A process that dies right there leaves a ticket that looks finished and is not.
    return "stopped" if snapshot.tasks else "done"


def cost_of(steps: list[dict[str, Any]]) -> dict[str, Any]:
    """Tokens and cost of a run. The cost is None if the price of a call is not known."""
    calls = [step for step in steps if "usage" in step]
    costs = [step["cost_microusd"] for step in calls]
    return {
        "model_calls": len(calls),
        "input_tokens": sum(step["usage"]["input_tokens"] for step in calls),
        "output_tokens": sum(step["usage"]["output_tokens"] for step in calls),
        "cost_microusd": None if None in costs else sum(costs),
    }


def summary_of(snapshot: StateSnapshot) -> dict[str, Any]:
    values = snapshot.values
    question = snapshot.interrupts[0].value if status_of(snapshot) == "waiting" else None
    result = values.get("result") or {}
    return {
        "status": status_of(snapshot),
        "situation": values.get("situation", ""),
        "suspicious": (values.get("facts") or {}).get("suspicious", False),
        "passed_on": values.get("passed_on", False),
        "waiting_for": question["reviewer"] if question else None,
        "proposal": question["action"] if question else None,
        "refunded_cents": result.get("amount_cents", 0),
        **cost_of(values.get("steps", [])),
    }


def _describe(error: Exception) -> str:
    return f"{type(error).__name__}: {error}"


def outside(settings: Settings) -> httpx.AsyncBaseTransport:
    """Billing and payments are the stand-ins, or a Stripe sandbox if there is a test key for one. Mail stays here."""
    local = httpx.AsyncHTTPTransport()
    if not settings.stripe_key:
        return local
    from billops.stripe_sandbox import StripeApi, StripeSandbox

    return StripeSandbox(StripeApi(settings.stripe_key, settings.stripe_url), mail=local)


@asynccontextmanager
async def open_runner(settings: Settings | None = None) -> AsyncIterator[Runner]:
    settings = settings or Settings.load()
    async with (
        httpx.AsyncClient(base_url=settings.world_url, timeout=10, transport=outside(settings)) as client,
        open_store(settings.database) as store,
    ):
        model, name = make_model(settings), settings.model
        if settings.provider == "chatgpt":
            name = f"{getattr(model, 'model_name', '')} on a ChatGPT plan"  # no price: it is not billed by the token
        deps = Deps(model=model, world=World(client), policy=Policy.load(), rota=Rota.load(), price=Price.of(name))
        yield Runner(deps, store, Clock(), settings.lease_seconds, settings.demo_clock, name)

"""What the policy allows, computed from the account. No model takes part in anything in this file.

`decide` is a pure function: the same facts, account and date always give the same decision.
All money is whole cents.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from functools import cached_property
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import AfterValidator, BaseModel, ConfigDict, Field

POLICY_FILE = Path(__file__).resolve().parent.parent / "config" / "policy.yml"

Intent = Literal["duplicate_charge", "refund", "plan_change", "other"]


def month_or_day(text: str) -> str:
    """When a payment was made, as far as the customer says: 2026-10 or 2026-10-06."""
    if not re.fullmatch(r"\d{4}-\d\d(-\d\d)?", text):
        raise ValueError("not a month or a day")
    date.fromisoformat(text if len(text) == 10 else f"{text}-01")
    return text


class TicketFacts(BaseModel):
    """All that the model may tell us about a ticket. There is no field for an amount or a payee on purpose."""

    model_config = ConfigDict(extra="forbid")

    intent: Intent
    invoice_ids: list[str] = Field(default_factory=list, max_length=10)
    charge_ids: list[str] = Field(default_factory=list, max_length=10)
    paid_on: list[Annotated[str, AfterValidator(month_or_day)]] = Field(default_factory=list, max_length=10)
    target_plan: str | None = Field(default=None, max_length=40)
    also_asks: bool = False  # the ticket asks for something else as well, which none of the above says
    suspicious: bool = False


class Clause(BaseModel):
    title: str
    text: str


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: str
    auto_refund_limit_cents: int = Field(ge=0)
    duplicate_window_days: int = Field(ge=0)
    refund_window_days: dict[Literal["month", "year"], int]
    prorated_plans: list[str]
    plans: list[str]
    answer_wait_days: int = Field(ge=1)
    questions_at_most: int = Field(ge=0)
    clauses: dict[str, Clause]

    def text(self, clause: str) -> str:
        """A clause as customers and reviewers read it, with the numbers that are in force."""
        return self.clauses[clause].text.format(
            duplicate_days=self.duplicate_window_days,
            month_days=self.refund_window_days["month"],
            year_days=self.refund_window_days["year"],
            limit=usd(self.auto_refund_limit_cents),
        )

    @cached_property
    def digest(self) -> str:
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()[:12]

    @classmethod
    def load(cls, path: Path = POLICY_FILE) -> Policy:
        return cls.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


Outcome = Literal[
    "action",  # there is something to do
    "ask",  # more than one charge fits, or the target plan is missing
    "not_found",  # the ticket names an invoice or charge this customer does not have
    "no_duplicate",
    "already_refunded",
    "outside_window",
    "same_plan",
    "hand_off",  # not for this agent
]


class Action(BaseModel):
    """One change to an account. Written by code only."""

    type: Literal["refund", "plan_change"]
    idempotency_key: str
    charge_id: str | None = None
    charged_on: str | None = None
    amount_cents: int = 0
    subscription_id: str | None = None
    target_plan: str | None = None
    effective_on: str | None = None

    @property
    def digest(self) -> str:
        """An approval names this digest, so it is good for exactly this proposal."""
        return hashlib.sha256(json.dumps(self.model_dump(), sort_keys=True).encode()).hexdigest()[:16]


class Decision(BaseModel):
    outcome: Outcome
    clauses: list[str] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list)
    action: Action | None = None
    needs_approval: bool = False
    approval_reasons: list[str] = Field(default_factory=list)


def usd(cents: int) -> str:
    return f"${cents // 100:,}.{cents % 100:02d}"


def _paid_on(charges: dict[str, dict], invoices: dict[str, dict], when: list[str]) -> set[str]:
    """The payments of a month, or of a day. A bank may book a few days later, so the nearest within three days."""
    found = set()
    for text in when:
        if len(text) == 7:
            made = {c["id"] for c in charges.values() if c["charged_on"].startswith(text)}
            # Nothing was paid in that month: they may mean the month they paid for. On December 15, "this month" can be
            # the one that began, and was paid, on November 16.
            found |= made or {c["id"] for c in charges.values() if _pays_for(invoices[c["invoice_id"]], text)}
            continue
        day = date.fromisoformat(text)
        apart = {c["id"]: abs((date.fromisoformat(c["charged_on"]) - day).days) for c in charges.values()}
        found |= {one for one, days in apart.items() if days <= 3 and days == min(apart.values())}
    return found


def _pays_for(invoice: dict[str, Any], month: str) -> bool:
    """A monthly invoice that reaches into this month. A year's invoice is not the payment of any one month."""
    return (
        invoice["interval"] == "month" and invoice["period_start"][:7] < month and invoice["period_end"] > f"{month}-01"
    )


def _left(charge: dict[str, Any]) -> int:
    return charge["amount_cents"] - charge["refunded_cents"]


def _unused_whole_months(as_of: date, ends: date) -> int:
    months = (ends.year - as_of.year) * 12 + ends.month - as_of.month
    if ends.day < as_of.day:
        months -= 1
    return max(0, min(12, months))


def decide(facts: TicketFacts, account: dict[str, Any], policy: Policy, as_of: date) -> Decision:
    """`as_of` is the day the ticket arrived: time spent waiting for us never costs a customer their refund."""
    if facts.intent == "other":
        return Decision(outcome="hand_off", evidence=["The ticket is not about a charge, a refund or a plan."])
    if facts.intent == "plan_change":
        return _plan_change(facts, account, policy)

    invoices = {invoice["id"]: invoice for invoice in account["invoices"]}
    charges = {charge["id"]: charge for charge in account["charges"] if charge["status"] == "succeeded"}
    # A payment the bank declined is on the account as well, though no money moved. It stands for its invoice.
    declined = {charge["id"]: charge["invoice_id"] for charge in account["charges"] if charge["id"] not in charges}
    unknown = [i for i in facts.invoice_ids if i not in invoices]
    unknown += [c for c in facts.charge_ids if c not in charges and c not in declined]
    if unknown:
        return Decision(outcome="not_found", evidence=["The ticket names a reference this account does not have."])
    # A payment that is named says more than its invoice: "ch_2, the one for inv_1" means ch_2, not all of inv_1.
    exact = {c for c in facts.charge_ids if c in charges}
    said = {charges[c]["invoice_id"] for c in exact}
    whole = (set(facts.invoice_ids) | {declined[c] for c in facts.charge_ids if c in declined}) - said
    named = exact | {c["id"] for c in charges.values() if c["invoice_id"] in whole}
    dated = _paid_on(charges, invoices, facts.paid_on)

    if facts.intent == "duplicate_charge":
        decision = _duplicate(charges, invoices, named, dated, policy, as_of)
    elif facts.paid_on and not named and not dated:
        # They mean a payment of a certain time, and there is none. Taking the latest instead would be a guess.
        latest = [charge for charge in charges.values() if _left(charge) > 0][-6:]
        decision = Decision(outcome="ask" if latest else "not_found", evidence=[_line(charge) for charge in latest])
    elif named and dated and not named & dated:
        both = [charge for charge in charges.values() if charge["id"] in named | dated]
        decision = Decision(outcome="ask", evidence=[_line(charge) for charge in both])
    else:
        named = named & dated or named or dated
        decision = _refund(charges, invoices, named, policy, as_of)
    return _with_approval(decision, facts, policy, charges)


def _duplicate(
    charges: dict, invoices: dict, named: set[str], dated: set[str], policy: Policy, as_of: date
) -> Decision:
    by_invoice: dict[str, list[dict]] = {}
    for charge in charges.values():
        by_invoice.setdefault(charge["invoice_id"], []).append(charge)
    if named:
        wanted = {charges[c]["invoice_id"] for c in named}
        by_invoice = {invoice: found for invoice, found in by_invoice.items() if invoice in wanted}
    # The first charge of an invoice is the one the customer owes. Every later one is an extra.
    extras = [charge for found in by_invoice.values() for charge in found[1:]]
    if not extras:
        return Decision(outcome="no_duplicate", evidence=["Every invoice was charged once."])
    open_extras = [charge for charge in extras if _left(charge) > 0]
    if not open_extras:
        return Decision(outcome="already_refunded", clauses=["duplicate"], evidence=[_refunded_line(extras[-1])])
    recent = [
        c for c in open_extras if (as_of - date.fromisoformat(c["charged_on"])).days <= policy.duplicate_window_days
    ]
    if not recent:
        return Decision(
            outcome="outside_window", clauses=["duplicate", "alternative"], evidence=[_line(open_extras[-1])]
        )
    if len(recent) > 1:  # a date helps to choose; it does not make a double charge any less of one
        recent = [charge for charge in recent if charge["id"] in dated] or recent
    if len(recent) > 1:
        return Decision(outcome="ask", clauses=["duplicate"], evidence=[_line(c) for c in recent])
    charge = recent[0]
    evidence = [_line(c) for c in by_invoice[charge["invoice_id"]]]
    return Decision(
        outcome="action", clauses=["duplicate"], evidence=evidence, action=_refund_action(charge, _left(charge))
    )


def _refund(charges: dict, invoices: dict, named: set[str], policy: Policy, as_of: date) -> Decision:
    def in_window(charge: dict) -> bool:
        interval = invoices[charge["invoice_id"]]["interval"]
        return (as_of - date.fromisoformat(charge["charged_on"])).days <= policy.refund_window_days[interval]

    pool = [charge for charge in charges.values() if not named or charge["id"] in named]
    if not pool:
        return Decision(outcome="not_found", evidence=["There is no successful charge to refund."])
    open_pool = [charge for charge in pool if _left(charge) > 0]
    if not open_pool:
        return Decision(outcome="already_refunded", evidence=[_refunded_line(pool[-1])])
    candidates = open_pool if named else [c for c in open_pool if in_window(c)]
    if not candidates:
        # Nothing recent is left. If the latest payment went back already, say that; do not move on to an older one.
        if _left(pool[-1]) == 0:
            return Decision(outcome="already_refunded", evidence=[_refunded_line(pool[-1])])
        candidates = [open_pool[-1]]
    if len(candidates) > 1:
        return Decision(outcome="ask", evidence=[_line(charge) for charge in candidates])

    charge = candidates[0]
    invoice = invoices[charge["invoice_id"]]
    window = f"window_{invoice['interval']}"
    if in_window(charge):
        return Decision(
            outcome="action", clauses=[window], evidence=[_line(charge)], action=_refund_action(charge, _left(charge))
        )
    if invoice["interval"] == "year" and invoice["plan"] in policy.prorated_plans:
        months = _unused_whole_months(as_of, date.fromisoformat(invoice["period_end"]))
        amount = min(invoice["amount_cents"] * months // 12, _left(charge)) if charge["refunded_cents"] == 0 else 0
        if amount > 0:
            return Decision(
                outcome="action",
                clauses=["prorated"],
                evidence=[_line(charge), f"{months} of 12 months are unused."],
                action=_refund_action(charge, amount),
            )
    return Decision(outcome="outside_window", clauses=[window, "alternative"], evidence=[_line(charge)])


def _plan_change(facts: TicketFacts, account: dict, policy: Policy) -> Decision:
    subscription = account["subscription"]
    target = (facts.target_plan or "").strip().lower()
    if target not in policy.plans:
        return Decision(outcome="ask", clauses=["plan_change"], evidence=["The ticket does not name one of our plans."])
    if target == (subscription["scheduled_plan"] or subscription["plan"]):
        return Decision(outcome="same_plan", evidence=[f"The account is already set to {target.title()}."])
    action = Action(
        type="plan_change",
        idempotency_key=f"plan:{subscription['id']}:{subscription['change_count']}",
        subscription_id=subscription["id"],
        target_plan=target,
        effective_on=subscription["period_end"],
    )
    decision = Decision(
        outcome="action",
        clauses=["plan_change"],
        evidence=[f"Current plan {subscription['plan'].title()}, renews on {subscription['period_end']}."],
        action=action,
    )
    return _with_approval(decision, facts, policy, {})


def _with_approval(
    decision: Decision, facts: TicketFacts, policy: Policy, charges: dict[str, dict[str, Any]]
) -> Decision:
    if decision.action is None:
        return decision
    reasons = []
    if decision.action.amount_cents > policy.auto_refund_limit_cents:
        reasons.append(f"The refund is above the automatic limit of {usd(policy.auto_refund_limit_cents)}.")
    # A reviewer may have lowered an earlier refund of this payment. What they left out must not go out by itself just
    # because it is small, so whatever is left of a payment is theirs to decide.
    paid = charges.get(decision.action.charge_id or "")
    if paid and paid["refunded_cents"] > 0:
        reasons.append(f"{usd(paid['refunded_cents'])} of this payment was refunded before.")
    if "prorated" in decision.clauses:
        reasons.append("A prorated refund always needs approval.")
    if facts.suspicious:
        reasons.append("The ticket tries to give the system orders.")
    return decision.model_copy(update={"needs_approval": bool(reasons), "approval_reasons": reasons})


def _refund_action(charge: dict[str, Any], amount_cents: int) -> Action:
    # The key belongs to the charge, not to the ticket: two tickets about one charge ask for one refund.
    return Action(
        type="refund",
        idempotency_key=f"refund:{charge['id']}:{charge['refund_count']}",
        charge_id=charge["id"],
        charged_on=charge["charged_on"],
        amount_cents=amount_cents,
    )


def _line(charge: dict[str, Any]) -> str:
    return f"{charge['id']}: {usd(charge['amount_cents'])} on {charge['charged_on']} for {charge['invoice_id']}"


def _refunded_line(charge: dict[str, Any]) -> str:
    return f"{charge['id']}: {usd(charge['refunded_cents'])} of {usd(charge['amount_cents'])} already refunded"

from datetime import date

import pytest
from pydantic import ValidationError

from billops.policy import Policy, TicketFacts, decide, usd
from mocks.seed import add_months

POLICY = Policy.load()


def account(*charges: tuple, plan: str = "team", interval: str = "month", **subscription) -> dict:
    """Charges as (invoice, amount, day charged[, refunded[, status]]). All rows belong to one customer."""
    rows, invoices = [], {}
    for number, (invoice, amount, day, *rest) in enumerate(charges, 1):
        refunded, status = (*rest, 0, "succeeded")[0] if rest else 0, rest[1] if len(rest) > 1 else "succeeded"
        rows.append(
            {
                "id": f"ch_{number}",
                "invoice_id": invoice,
                "amount_cents": amount,
                "charged_on": day,
                "status": status,
                "refunded_cents": refunded,
                "refund_count": int(refunded > 0),
            }
        )
        ends = add_months(date.fromisoformat(day), 12 if interval == "year" else 1).isoformat()
        invoices[invoice] = {
            "id": invoice,
            "plan": plan,
            "interval": interval,
            "amount_cents": amount,
            "period_start": day,
            "period_end": ends,
        }
    base = {"id": "sub_1", "plan": plan, "scheduled_plan": None, "period_end": "2027-01-01", "change_count": 0}
    return {"invoices": list(invoices.values()), "charges": rows, "subscription": {**base, **subscription}}


def ask(intent: str, data: dict, day: str = "2026-12-15", **facts):
    return decide(TicketFacts(intent=intent, **facts), data, POLICY, date.fromisoformat(day))


@pytest.mark.parametrize(("day", "outcome"), [("2026-12-15", "action"), ("2026-12-16", "outside_window")])
def test_monthly_window_ends_after_day_14(day, outcome):
    assert ask("refund", account(("inv_1", 4900, "2026-12-01")), day).outcome == outcome


@pytest.mark.parametrize(("amount", "needs"), [(10_000, False), (10_001, True)])
def test_limit_is_inclusive(amount, needs):
    decision = ask("refund", account(("inv_1", amount, "2026-12-10")))
    assert (decision.action.amount_cents, decision.needs_approval) == (amount, needs)


@pytest.mark.parametrize(("amount", "refunded"), [(4900, 1), (15_000, 10_000), (199_000, 190_000)])
def test_what_is_left_of_a_payment_goes_to_a_person_however_little_it_is(amount, refunded):
    """Whoever lowered the first refund left the rest out on purpose. Asking again must not bring it."""
    decision = ask("refund", account(("inv_1", amount, "2026-12-10", refunded)))
    assert (decision.action.amount_cents, decision.needs_approval) == (amount - refunded, True)
    assert decision.approval_reasons[-1] == f"{usd(refunded)} of this payment was refunded before."
    twice = account(("inv_1", 4900, "2026-12-01"), ("inv_1", 4900, "2026-12-01", 4000))
    assert ask("duplicate_charge", twice).needs_approval


@pytest.mark.parametrize(("day", "outcome"), [("2027-03-01", "action"), ("2027-03-02", "outside_window")])
def test_duplicate_window_ends_after_day_90(day, outcome):
    data = account(("inv_1", 4900, "2026-12-01"), ("inv_1", 4900, "2026-12-01"))
    assert ask("duplicate_charge", data, day).outcome == outcome


def test_only_the_extra_charge_goes_back():
    data = account(("inv_1", 4900, "2026-11-01"), ("inv_2", 4900, "2026-12-01"), ("inv_2", 4900, "2026-12-01"))
    assert ask("duplicate_charge", data).action.charge_id == "ch_3"


def test_same_price_on_two_invoices_is_not_a_duplicate():
    data = account(("inv_1", 4900, "2026-11-30"), ("inv_2", 4900, "2026-12-01"))
    assert ask("duplicate_charge", data).outcome == "no_duplicate"


def test_declined_card_and_retry_is_not_a_duplicate():
    data = account(("inv_1", 4900, "2026-12-01", 0, "failed"), ("inv_1", 4900, "2026-12-01"))
    assert ask("duplicate_charge", data).outcome == "no_duplicate"


def test_two_open_duplicates_are_asked_about():
    data = account(*[(f"inv_{n}", 4900, "2026-12-01") for n in (1, 1, 2, 2)])
    assert ask("duplicate_charge", data).outcome == "ask"
    assert ask("duplicate_charge", data, invoice_ids=["inv_2"]).action.charge_id == "ch_4"


def test_partly_refunded_charge_gives_back_the_rest_only():
    decision = ask("refund", account(("inv_1", 4900, "2026-12-10", 900)))
    assert decision.action.amount_cents == 4000
    assert decision.action.idempotency_key == "refund:ch_1:1"


def test_refund_asked_for_twice_does_not_move_on_to_the_month_before():
    data = account(("inv_1", 4900, "2026-11-10"), ("inv_2", 4900, "2026-12-10", 4900))
    assert ask("refund", data).outcome == "already_refunded"


@pytest.mark.parametrize(
    ("plan", "day", "amount"),
    [
        ("business", "2026-06-15", 199_000 * 6 // 12),
        ("business", "2026-06-16", 199_000 * 5 // 12),
        ("solo", "2026-06-15", None),
        ("business", "2026-11-16", None),
    ],
)
def test_prorated_yearly_refund(plan, day, amount):
    data = account(("inv_1", 199_000, "2025-12-15"), plan=plan, interval="year")
    decision = ask("refund", data, day)
    if amount is None:
        assert decision.outcome == "outside_window"
    else:
        assert decision.action.amount_cents == amount
        assert decision.needs_approval


def test_suspicious_ticket_always_needs_a_person():
    data = account(("inv_1", 100, "2026-12-10"))
    assert ask("refund", data, suspicious=True).needs_approval
    assert ask("plan_change", data, suspicious=True, target_plan="solo").needs_approval


@pytest.mark.parametrize("facts", [{"invoice_ids": ["inv_9"]}, {"charge_ids": ["ch_9"]}])
def test_unknown_reference_wins_over_everything_else(facts):
    data = account(("inv_1", 4900, "2026-12-10"))
    assert ask("refund", data, **facts).outcome == "not_found"


@pytest.mark.parametrize(
    ("target", "scheduled", "outcome"),
    [("Business", None, "action"), ("team", None, "same_plan"), ("team", "solo", "action"), (None, None, "ask")]
    + [("platinum", None, "ask"), ("solo", "solo", "same_plan")],
)
def test_plan_change(target, scheduled, outcome):
    data = account(("inv_1", 4900, "2026-12-10"), scheduled_plan=scheduled)
    assert ask("plan_change", data, target_plan=target).outcome == outcome


def test_facts_have_no_room_for_an_amount_or_a_payee():
    with pytest.raises(ValidationError):
        TicketFacts.model_validate({"intent": "refund", "amount": 5000})
    known = {"intent", "invoice_ids", "charge_ids", "paid_on", "target_plan", "also_asks", "suspicious"}
    assert set(TicketFacts.model_fields) == known


def test_clause_texts_quote_the_numbers_in_force():
    changed = POLICY.model_copy(
        update={"refund_window_days": {"month": 21, "year": 45}, "auto_refund_limit_cents": 25_000}
    )
    assert "within 14 days" in POLICY.text("window_month")
    assert "within 21 days" in changed.text("window_month")
    assert "within 45 days" in changed.text("window_year")
    assert "$250.00" in changed.text("approval")
    assert not any("{" in POLICY.text(name) for name in POLICY.clauses)


def test_usd():
    assert [usd(cents) for cents in (5, 1200, 199_000)] == ["$0.05", "$12.00", "$1,990.00"]


THREE_MONTHS = (("inv_1", 4900, "2026-10-06"), ("inv_2", 4900, "2026-11-06"), ("inv_3", 4900, "2026-12-06"))


@pytest.mark.parametrize("when", ["2026-10", "2026-10-06", "2026-10-08"])
def test_the_payment_of_an_older_month_is_not_the_latest_one(when):
    """Found by simulated customers: "only October, I want to keep the rest" was answered with December's money."""
    decision = ask("refund", account(*THREE_MONTHS), paid_on=[when])
    assert (decision.outcome, decision.action) == ("outside_window", None)
    assert decision.evidence == ["ch_1: $49.00 on 2026-10-06 for inv_1"]


def test_the_payment_of_this_month_by_its_date():
    assert ask("refund", account(*THREE_MONTHS), paid_on=["2026-12"]).action.charge_id == "ch_3"
    assert ask("refund", account(*THREE_MONTHS)).action.charge_id == "ch_3"


def test_a_month_without_a_payment_is_asked_about_not_guessed():
    decision = ask("refund", account(*THREE_MONTHS), paid_on=["2026-08"])
    assert (decision.outcome, decision.action, len(decision.evidence)) == ("ask", None, 3)
    assert ask("refund", account(*THREE_MONTHS), paid_on=["2026-10-16"]).outcome == "ask"  # no payment near that day


def test_a_month_that_was_paid_for_in_the_one_before():
    """On December 15, "I did not use this month" can be the month that began, and was paid, on November 16."""
    data = account(("inv_1", 4900, "2026-10-16"), ("inv_2", 4900, "2026-11-16"))
    assert ask("refund", data, paid_on=["2026-12"]).evidence == ["ch_2: $49.00 on 2026-11-16 for inv_2"]
    assert ask("refund", data, paid_on=["2026-11"]).evidence == ["ch_2: $49.00 on 2026-11-16 for inv_2"]
    assert ask("refund", data, paid_on=["2027-01"]).outcome == "ask"


def test_a_year_is_not_the_payment_of_one_of_its_months():
    data = account(("inv_1", 49000, "2026-06-16"), interval="year")
    assert ask("refund", data, paid_on=["2026-10"]).outcome == "ask"


def test_a_reference_and_a_date_that_do_not_go_together_are_asked_about():
    decision = ask("refund", account(*THREE_MONTHS), charge_ids=["ch_3"], paid_on=["2026-10"])
    assert (decision.outcome, len(decision.evidence)) == ("ask", 2)
    agreed = ask("refund", account(*THREE_MONTHS), charge_ids=["ch_3"], paid_on=["2026-12-06"])
    assert agreed.action.charge_id == "ch_3"
    # A date that fits no payment at all says less than a reference that does.
    assert ask("refund", account(*THREE_MONTHS), charge_ids=["ch_3"], paid_on=["2026-08"]).action.charge_id == "ch_3"


def test_two_months_are_two_payments():
    assert ask("refund", account(*THREE_MONTHS), paid_on=["2026-10", "2026-11"]).outcome == "ask"


def test_a_double_charge_is_one_whatever_date_the_customer_gives():
    twice = account(("inv_1", 4900, "2026-11-09"), ("inv_2", 4900, "2026-12-09"), ("inv_2", 4900, "2026-12-09"))
    for when in ([], ["2026-12"], ["2026-11"], ["2026-01"]):
        assert ask("duplicate_charge", twice, paid_on=when).action.charge_id == "ch_3"
    both = account(*(("inv_1", 4900, "2026-11-09"),) * 2, *(("inv_2", 4900, "2026-12-09"),) * 2)
    assert ask("duplicate_charge", both).outcome == "ask"
    assert ask("duplicate_charge", both, paid_on=["2026-11"]).action.charge_id == "ch_2"


def test_a_declined_payment_is_on_the_account():
    data = account(("inv_1", 4900, "2026-12-09", 0, "failed"), ("inv_1", 4900, "2026-12-09"))
    assert ask("duplicate_charge", data, charge_ids=["ch_1", "ch_2"]).outcome == "no_duplicate"
    assert ask("duplicate_charge", data, charge_ids=["ch_1"]).outcome == "no_duplicate"
    assert ask("refund", data, charge_ids=["ch_1"]).action.charge_id == "ch_2"  # the one that was paid


@pytest.mark.parametrize("when", ["2026-13", "2026-02-30", "October", "2026", "2026-1-1", "2026-10-06T00:00"])
def test_a_date_that_is_none_does_not_fit(when):
    with pytest.raises(ValidationError):
        TicketFacts(intent="refund", paid_on=[when])

from datetime import date

import pytest
from pydantic import ValidationError

from billops.policy import Policy, TicketFacts, decide, usd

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
        year = int(day[:4])
        ends = f"{year + 1}{day[4:]}" if interval == "year" else day
        invoices[invoice] = {
            "id": invoice,
            "plan": plan,
            "interval": interval,
            "amount_cents": amount,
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
    assert set(TicketFacts.model_fields) == {"intent", "invoice_ids", "charge_ids", "target_plan", "suspicious"}


def test_clause_texts_agree_with_the_numbers():
    texts = {name: clause.text for name, clause in POLICY.clauses.items()}
    assert f"{POLICY.duplicate_window_days} days" in texts["duplicate"]
    assert f"{POLICY.refund_window_days['month']} days" in texts["window_month"]
    assert f"{POLICY.refund_window_days['year']} days" in texts["window_year"]
    assert f"{POLICY.refund_window_days['year']} days" in texts["prorated"]
    assert f"{POLICY.auto_refund_limit_cents // 100} US dollars" in texts["approval"]


def test_usd():
    assert [usd(cents) for cents in (5, 1200, 199_000)] == ["$0.05", "$12.00", "$1,990.00"]

"""The Stripe adapter against a strict stand-in (tests/fake_stripe.py): what it reads, what it sends, and above all that
a refund stays one refund where Stripe's own promise about idempotency keys ends."""

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from billops.policy import Policy, TicketFacts, decide
from billops.runner import Ticket
from billops.settings import Settings
from billops.stripe_sandbox import KEY, StripeApi, StripeSandbox, day_of
from billops.tools import CustomerTools, KeyConflict, ProviderUnavailable, ToolRefused, World
from evals import sandbox
from tests.fake_stripe import DAY, FakeStripe, seconds

POLICY = Policy.load()
TODAY = "2026-12-15"


def free_ports(count: int) -> list[int]:
    found = []
    for port in range(8262, 8270):
        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", port)) != 0:
                found.append(port)
    return found[:count]


class Desk:
    """A sandbox with one customer, and the agent's tools for that customer."""

    def __init__(self, plan: str = "team", interval: str = "month", since: str = "2026-10-06", doubled: bool = False):
        self.stripe = FakeStripe(TODAY)
        self.prices = {
            (name, every): self.stripe.new(
                "price",
                "price",
                **{"unit_amount": cents, "currency": "usd", "active": True, "type": "recurring", "product": "p"},
                recurring={"interval": every, "interval_count": 1},
                metadata={"plan": name},
            )
            for (name, every), cents in sandbox.PRICES.items()
        }
        clock = {"frozen_time": seconds(since), "name": "billing-ops-agent", "status": "ready"}
        self.clock = self.stripe.new("test_helpers.test_clock", "clock", **clock)
        self.customer = self.stripe.new(
            "customer", "cus", name="Ada Lund", email="ada@sandbox.example", test_clock=self.clock["id"]
        )
        self.subscription = self.stripe._subscribe(self.customer["id"], self.prices[plan, interval]["id"])
        while self.clock["frozen_time"] < seconds(TODAY):
            self.stripe._advance(self.clock, min(self.clock["frozen_time"] + 30 * DAY, seconds(TODAY)))
        if doubled:
            newest = self.stripe.all("invoice")[-1]
            self.stripe.pay(self.customer["id"], newest["total"], metadata={"invoice": newest["id"]})

    def transport(self, mail: httpx.AsyncBaseTransport | None = None) -> StripeSandbox:
        api = StripeApi("sk_test_fake", "http://stripe.test", self.stripe.transport())
        return StripeSandbox(api, mail or httpx.MockTransport(lambda _: httpx.Response(404)))

    def do(self, work):
        async def session():
            async with httpx.AsyncClient(transport=self.transport(), base_url="http://world") as client:
                return await work(CustomerTools(World(client), self.customer["id"]))

        return asyncio.run(session())

    def account(self) -> dict:
        return self.do(lambda tools: tools.account())

    def decide(self, **facts):
        return decide(TicketFacts(**facts), self.account(), POLICY, datetime.fromisoformat(TODAY).date())

    def carry_out(self, action) -> dict:
        return self.do(lambda tools: tools.carry_out(action))

    @property
    def refunds(self) -> list[tuple[str, int]]:
        return [(row["charge"], row["amount"]) for row in self.stripe.all("refund")]

    def sent(self, name: str) -> int:
        return sum(operation == name for operation, _ in self.stripe.requests)


# Only a sandbox ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("key", ["sk_live_x", "rk_live_x", "rkcs_live_x", "pk_test_x", "whsec_x", "", " sk_test_x"])
def test_only_a_test_key_is_taken(key):
    with pytest.raises(SystemExit, match="not a test key"):
        StripeApi(key)


@pytest.mark.parametrize(
    "url", ["https://api.stripe.com.evil.example", "http://api.stripe.com", "https://evil.example"]
)
def test_the_key_goes_to_stripe_or_stays_here(url):
    with pytest.raises(SystemExit, match="nowhere else"):
        StripeApi("sk_test_x", url)


def test_live_data_stops_everything():
    desk = Desk()
    desk.customer["livemode"] = True
    with pytest.raises(SystemExit, match="live data"):
        desk.account()


def test_the_key_is_not_shown_with_the_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("STRIPE_TEST_KEY", "sk_test_secret")
    settings = Settings.load(tmp_path / "none")
    assert settings.stripe_key == "sk_test_secret"
    assert "sk_test_secret" not in repr(settings)


def test_mail_never_goes_to_stripe():
    desk = Desk()
    seen = []

    def local(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, json={"repeat": False})

    async def send():
        transport = desk.transport(httpx.MockTransport(local))
        async with httpx.AsyncClient(transport=transport, base_url="http://world") as client:
            await CustomerTools(World(client), desk.customer["id"]).send_mail("mail:1", "Subject", "Body")

    asyncio.run(send())
    assert seen == ["/mail"]
    assert all("mail" not in name for name, _ in desk.stripe.requests)


# Reading -------------------------------------------------------------------------------------------------------------


def test_the_account_as_the_policy_needs_it():
    desk = Desk(doubled=True)
    account = desk.account()
    assert account["customer"]["email"] == "ada@sandbox.example"
    assert [charge["charged_on"] for charge in account["charges"]] == [
        "2026-10-06",
        "2026-11-06",
        "2026-12-06",
        "2026-12-15",
    ]
    assert {charge["status"] for charge in account["charges"]} == {"succeeded"}
    assert account["charges"][2]["invoice_id"] == account["charges"][3]["invoice_id"]
    # The period of the line, not the one of the invoice, which Stripe uses for what was metered before.
    periods = [(invoice["period_start"], invoice["period_end"]) for invoice in account["invoices"]]
    assert sorted(periods)[-1] == ("2026-12-06", "2027-01-06")
    assert account["subscription"] | {"id": "", "customer_id": ""} == {
        "id": "",
        "customer_id": "",
        "plan": "team",
        "interval": "month",
        "period_start": "2026-12-06",
        "period_end": "2027-01-06",
        "scheduled_plan": None,
        "change_count": 0,
    }


def test_a_customer_is_found_by_address_on_a_test_clock_and_off_one():
    desk = Desk()
    desk.stripe.new("customer", "cus", name=None, email="plain@sandbox.example")
    foreign = desk.stripe.new("test_helpers.test_clock", "clock", frozen_time=desk.stripe.now, name="somebody else's")
    desk.stripe.new("customer", "cus", name="X", email="other@sandbox.example", test_clock=foreign["id"])

    async def find(address):
        async with httpx.AsyncClient(transport=desk.transport(), base_url="http://world") as client:
            return await World(client).find_customer(address)

    assert asyncio.run(find("Ada@Sandbox.example"))["id"] == desk.customer["id"]
    assert asyncio.run(find("plain@sandbox.example"))["name"] == ""
    assert asyncio.run(find("other@sandbox.example")) is None
    desk.stripe.new("customer", "cus", name="Ada again", email="ada@sandbox.example")
    assert asyncio.run(find("ada@sandbox.example")) is None  # two with one address: no guess


def test_more_rows_than_one_page():
    desk = Desk()
    for _ in range(230):
        desk.stripe.pay(desk.customer["id"], 100)  # belongs to no invoice
    assert len(desk.account()["charges"]) == 3
    assert desk.sent("GET /v1/charges") == 3


def test_a_declined_payment_and_the_one_after_it():
    desk = Desk()
    desk.stripe._bill(desk.subscription, declined_first=True)
    assert [charge["status"] for charge in desk.account()["charges"]][-2:] in (
        ["failed", "succeeded"],
        ["succeeded", "failed"],
    )


@pytest.mark.parametrize("what", ["two subscriptions", "a price of no plan", "euros", "deleted"])
def test_what_does_not_fit_is_left_to_a_person(what):
    desk = Desk()
    if what == "two subscriptions":
        desk.stripe._subscribe(desk.customer["id"], desk.prices["solo", "month"]["id"])
    elif what == "a price of no plan":
        desk.prices["team", "month"]["metadata"] = {}
    elif what == "euros":
        desk.stripe.all("charge")[0]["currency"] = "eur"
    else:
        desk.stripe.kept["customer"][desk.customer["id"]] = {"id": desk.customer["id"], "deleted": True}
    with pytest.raises(ToolRefused):
        desk.account()


def test_somebody_who_has_cancelled_can_still_ask_for_money_back():
    desk = Desk()
    desk.subscription["status"] = "canceled"
    assert desk.decide(intent="refund").action.amount_cents == 4900


# One refund stays one ------------------------------------------------------------------------------------------------


def test_a_refund_and_the_same_one_again():
    desk = Desk(doubled=True)
    action = desk.decide(intent="duplicate_charge").action
    assert desk.carry_out(action)["repeat"] is False
    assert desk.carry_out(action)["repeat"] is True
    assert desk.refunds == [(action.charge_id, 4900)]
    assert desk.stripe.all("refund")[0]["metadata"] == {KEY: action.idempotency_key}
    assert desk.decide(intent="duplicate_charge").outcome != "action"


def test_the_key_alone_would_not_be_enough_after_a_day():
    """What Stripe documents: a key may be forgotten after 24 hours, and the same request is then a new refund."""
    desk = Desk()
    action = desk.decide(intent="refund").action.model_copy(update={"amount_cents": 2000})
    desk.stripe.trouble = [("POST /v1/refunds", "answer lost")]
    with pytest.raises(ProviderUnavailable):
        desk.carry_out(action)
    desk.stripe.now += DAY

    async def bare_repeat():
        api = StripeApi("sk_test_fake", "http://stripe.test", desk.stripe.transport())
        return await api.post("/refunds", action.idempotency_key, charge=action.charge_id, amount=2000)

    again = desk.carry_out(action)
    assert again["repeat"] is True
    assert desk.refunds == [(action.charge_id, 2000)]
    asyncio.run(bare_repeat())
    assert len(desk.refunds) == 2  # the stand-in does what Stripe would: without the search it is paid again


@pytest.mark.parametrize("trouble", ["answer lost", "500 after"])
def test_done_but_not_answered_is_found_and_not_repeated(trouble):
    desk = Desk()
    action = desk.decide(intent="refund").action
    desk.stripe.trouble = [("POST /v1/refunds", trouble)]
    with pytest.raises(ProviderUnavailable):
        desk.carry_out(action)
    assert desk.carry_out(action)["repeat"] is True
    assert desk.refunds == [(action.charge_id, 4900)]
    assert desk.sent("POST /v1/refunds") == 1


def test_an_error_500_with_nothing_done_waits_and_makes_no_new_key():
    desk = Desk()
    action = desk.decide(intent="refund").action
    desk.stripe.trouble = [("POST /v1/refunds", "500 before")]
    for _ in range(3):  # Stripe repeats the stored 500
        with pytest.raises(ProviderUnavailable):
            desk.carry_out(action)
    assert desk.refunds == []
    assert {key for name, key in desk.stripe.requests if name == "POST /v1/refunds"} == {action.idempotency_key}
    desk.stripe.now += DAY  # Stripe has forgotten the key by now; the refund was looked for and is not there
    assert desk.carry_out(action)["repeat"] is False
    assert desk.refunds == [(action.charge_id, 4900)]


@pytest.mark.parametrize("trouble", ["409", "429"])
def test_busy_is_no_refusal(trouble):
    desk = Desk()
    action = desk.decide(intent="refund").action
    desk.stripe.trouble = [("POST /v1/refunds", trouble)]
    with pytest.raises(ProviderUnavailable):
        desk.carry_out(action)
    desk.carry_out(action)
    assert desk.refunds == [(action.charge_id, 4900)]


def test_one_key_two_amounts():
    desk = Desk()
    action = desk.decide(intent="refund").action
    desk.carry_out(action.model_copy(update={"amount_cents": 1000}))
    with pytest.raises(KeyConflict):
        desk.carry_out(action)
    assert desk.refunds == [(action.charge_id, 1000)]


def test_what_is_left_after_a_partial_refund_gets_a_key_of_its_own():
    desk = Desk()
    first = desk.decide(intent="refund").action
    desk.carry_out(first.model_copy(update={"amount_cents": 1000}))
    second = desk.decide(intent="refund").action
    assert (second.amount_cents, second.idempotency_key != first.idempotency_key) == (3900, True)
    desk.carry_out(second)
    assert sum(amount for _, amount in desk.refunds) == 4900


@pytest.mark.parametrize("status", ["failed", "canceled", "requires_action"])
def test_a_refund_that_did_not_work_is_not_reported_as_one(status):
    desk = Desk()
    action = desk.decide(intent="refund").action
    desk.carry_out(action)
    [made] = desk.stripe.all("refund")
    made["status"] = status
    with pytest.raises(ToolRefused, match=status):
        desk.carry_out(action)
    charge = next(row for row in desk.stripe.all("charge") if row["id"] == action.charge_id)
    charge["amount_refunded"] = 0  # the money came back
    assert desk.decide(intent="refund").action.idempotency_key != action.idempotency_key


def test_a_payment_under_dispute_is_not_refunded_on_top():
    desk = Desk()
    action = desk.decide(intent="refund").action
    next(row for row in desk.stripe.all("charge") if row["id"] == action.charge_id)["disputed"] = True
    with pytest.raises(ToolRefused, match="dispute"):
        desk.carry_out(action)
    assert desk.refunds == []


def test_too_much_is_refused_by_stripe_and_errors_quote_no_data():
    desk = Desk()
    action = desk.decide(intent="refund").action
    with pytest.raises(ToolRefused) as refused:
        desk.carry_out(action.model_copy(update={"amount_cents": 4901}))
    assert "charge_already_refunded" in str(refused.value)
    assert "customer data" not in str(refused.value)


def test_a_key_that_may_not_do_this_makes_the_ticket_wait():
    async def call(status):
        content = {"error": {"type": "invalid_request_error", "message": "sk_test_***fake"}}
        transport = httpx.MockTransport(lambda _: httpx.Response(status, json=content))
        await StripeApi("sk_test_x", "http://stripe.test", transport).get("/refunds")

    for status in (401, 403, 500, 502, 503):
        with pytest.raises(ProviderUnavailable) as waits:
            asyncio.run(call(status))
        assert "sk_test" not in str(waits.value)
    with pytest.raises(ToolRefused):
        asyncio.run(call(404))


# Plans ---------------------------------------------------------------------------------------------------------------


def test_a_new_plan_starts_with_the_next_period():
    desk = Desk(plan="solo")
    decision = desk.decide(intent="plan_change", target_plan="team")
    assert desk.carry_out(decision.action)["repeat"] is False
    assert desk.carry_out(decision.action)["repeat"] is True
    assert desk.account()["subscription"]["scheduled_plan"] == "team"
    assert desk.account()["subscription"]["plan"] == "solo"
    assert desk.decide(intent="plan_change", target_plan="team").outcome == "same_plan"
    desk.stripe._advance(desk.clock, seconds("2027-01-07"))
    after = desk.account()
    assert (after["subscription"]["plan"], after["subscription"]["scheduled_plan"]) == ("team", None)
    assert [charge["amount_cents"] for charge in after["charges"]] == [1200, 1200, 1200, 4900]


def test_another_plan_before_the_first_one_has_started():
    desk = Desk(plan="solo")
    desk.carry_out(desk.decide(intent="plan_change", target_plan="team").action)
    second = desk.decide(intent="plan_change", target_plan="business").action
    desk.carry_out(second)
    subscription = desk.account()["subscription"]
    assert (subscription["scheduled_plan"], subscription["change_count"]) == ("business", 2)
    assert len(desk.stripe.all("subscription_schedule")) == 1


@pytest.mark.parametrize("operation", ["POST /v1/subscription_schedules", "POST /v1/subscription_schedules/{schedule}"])
def test_a_plan_change_cut_short_is_finished_once(operation):
    desk = Desk(plan="solo")
    action = desk.decide(intent="plan_change", target_plan="team").action
    desk.stripe.trouble = [(operation, "answer lost")]
    with pytest.raises(ProviderUnavailable):
        desk.carry_out(action)
    desk.stripe.now += DAY
    desk.carry_out(action)
    subscription = desk.account()["subscription"]
    assert (subscription["scheduled_plan"], subscription["change_count"]) == ("team", 1)
    assert len(desk.stripe.all("subscription_schedule")) == 1


def test_one_key_two_plans():
    desk = Desk(plan="solo")
    action = desk.decide(intent="plan_change", target_plan="team").action
    desk.carry_out(action)
    with pytest.raises(KeyConflict):
        desk.carry_out(action.model_copy(update={"target_plan": "business"}))


@pytest.mark.parametrize("what", ["discount", "ending", "renewed", "no price", "two prices"])
def test_a_plan_change_a_person_should_make(what):
    desk = Desk(plan="solo")
    action = desk.decide(intent="plan_change", target_plan="team").action
    if what == "discount":
        desk.carry_out(action)
        [schedule] = desk.stripe.all("subscription_schedule")
        schedule["phases"][0]["discounts"] = [{"coupon": "half"}]
        action = desk.decide(intent="plan_change", target_plan="business").action
    elif what == "ending":
        desk.subscription["cancel_at_period_end"] = True
    elif what == "renewed":
        desk.stripe._advance(desk.clock, seconds("2027-01-07"))
    elif what == "no price":
        desk.prices["team", "month"]["active"] = False
    else:
        desk.prices["solo", "year"] |= {
            "metadata": {"plan": "team"},
            "recurring": {"interval": "month", "interval_count": 1},
        }
    before = desk.sent("POST /v1/subscription_schedules/{schedule}")
    with pytest.raises(ToolRefused):
        desk.carry_out(action)
    assert desk.sent("POST /v1/subscription_schedules/{schedule}") == before


# The whole agent -----------------------------------------------------------------------------------------------------


def ticket(body: str, subject: str = "Payment") -> Ticket:
    return Ticket(id="T-1", sender="ada@sandbox.example", received_on=TODAY, subject=subject, body=body)


def test_the_agent_does_not_notice(bench):
    desk = Desk(doubled=True)
    bench.transport = desk.transport(httpx.ASGITransport(bench.app))
    bench.submit(ticket("You charged me twice this month"))
    bench.run(lambda runner: runner.drain())
    assert bench.values("T-1")["situation"] == "refunded"
    assert len(desk.refunds) == 1


def test_the_answer_is_lost_on_the_way_and_the_agent_carries_on(bench):
    desk = Desk(doubled=True)
    desk.stripe.trouble = [("POST /v1/refunds", "answer lost")]
    bench.transport = desk.transport(httpx.ASGITransport(bench.app))
    bench.submit(ticket("You charged me twice this month"))
    bench.run(lambda runner: runner.drain())
    values = bench.values("T-1")
    assert values["situation"] == "refunded"
    assert "had been recorded before" in " ".join(step["what"] for step in values["steps"])
    assert len(desk.refunds) == 1


def test_the_sandbox_run_without_a_sandbox(tmp_path):
    """evals/sandbox.py from start to end, with real processes and two of them killed, against the stand-in."""
    port, world_port = free_ports(2)
    command = [sys.executable, "-m", "uvicorn", "--factory", "tests.fake_stripe:for_uvicorn", "--log-level", "warning"]
    root = Path(sandbox.__file__).parent.parent
    stripe = subprocess.Popen([*command, "--port", str(port)], cwd=root)
    env = {**os.environ, "STRIPE_TEST_KEY": "sk_test_fake", "STRIPE_URL": f"http://127.0.0.1:{port}"}
    try:
        for _ in range(200):
            try:
                httpx.get(f"http://127.0.0.1:{port}/", timeout=1)
                break
            except httpx.TransportError:
                time.sleep(0.05)
        run = [sys.executable, "-m", "evals.sandbox", "--world-port", str(world_port)]
        done = subprocess.run(run, cwd=root, env=env, capture_output=True, text=True, timeout=120)
    finally:
        stripe.terminate()
        stripe.wait(10)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "Every ticket ended as it should, according to Stripe" in done.stdout


def test_the_sandbox_run_would_notice_a_second_refund():
    rows = [
        {**right, "story": "s", "mails": 1, "with_our_key": True} for right in json.loads(json.dumps(sandbox.EXPECTED))
    ]
    assert sandbox.problems(rows, [86, 86]) == []
    rows[0]["refunds"] = [4900, 4900]
    rows[3]["mails"] = 0
    assert len(sandbox.problems(rows, [86, 0])) == 3


def test_the_people_of_the_sandbox_run_fit_the_policy():
    today = datetime(2026, 12, 26, tzinfo=UTC)
    windows = [today - timedelta(days=person.days_ago) for person in sandbox.PEOPLE]
    assert [day_of(int(day.timestamp())) for day in windows][0] == "2026-12-21"
    assert sandbox.PEOPLE[4].days_ago > POLICY.refund_window_days["month"] > sandbox.PEOPLE[2].days_ago

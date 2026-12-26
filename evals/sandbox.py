"""The agent against a Stripe sandbox: five customers, five tickets, two killed workers, and then a look at Stripe itself.

    python -m evals.sandbox            # needs STRIPE_TEST_KEY in .env; writes evals/results/stripe.json with --write
    python -m evals.sandbox --keep     # leaves the customers in the sandbox, to look at them in the dashboard

It creates one test clock with one customer for each ticket, lets the months pass on it, so that Stripe itself bills the
subscriptions, and then runs the agent in processes of its own, as the demo does. The verdict comes from what Stripe
says afterwards, not from what the agent believes. At the end the test clocks are deleted, and their customers with them.
Prices stay: Stripe cannot delete them. No mail is sent; replies go to the local stand-in.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from billops import faults
from billops.demo import start_world
from billops.settings import Settings
from billops.stripe_sandbox import CHANGES, CLOCK_NAME, KEY, StripeApi
from mocks.seed import PRICES, add_months, build

RESULT = Path(__file__).parent / "results" / "stripe.json"
CARD = "pm_card_bypassPending"  # a test card whose money can be paid back at once
REVIEWER = "dana@quillmere.example"


@dataclass(frozen=True)
class Person:
    name: str
    plan: str
    interval: str
    days_ago: int  # when the last period began
    periods: int
    doubled: bool
    subject: str
    body: str
    story: str

    @property
    def email(self) -> str:
        return f"{self.name.split()[0].lower()}@sandbox.example"


PEOPLE = [
    Person(
        "Ada Lund", "team", "month", 5, 2, True, "Charged twice", "You charged me twice this month. Please fix it.",
        "Double charge, refunded without anybody",
    ),
    Person(
        "Nora Hale", "business", "year", 10, 1, False, "Refund", "The project was cancelled. I want a refund, please.",
        "Above the limit: held, lowered to $1,500 by a reviewer, refunded",
    ),
    Person(
        "Milo Ellery", "team", "month", 4, 2, True, "Double payment", "You took the money two times. One back, please.",
        "Killed after Stripe made the refund and before the agent saved it",
    ),
    Person(
        "June Grove", "solo", "month", 12, 1, False, "Bigger plan", "Can you upgrade me to the Team plan?",
        "Plan change, killed before the answer was saved",
    ),
    Person(
        "Ben Marsh", "team", "month", 25, 2, False, "Refund please", "I hardly used the app. Can I get a refund?",
        "Past the refund window: nothing is paid",
    ),
]  # fmt: skip


async def seed(api: StripeApi, run: str, today: datetime) -> dict[str, dict[str, Any]]:
    """Plans, clocks, customers, subscriptions, and the months that pass. Safe to repeat with the same `run`."""
    prices = {
        (row["metadata"].get("plan"), row["recurring"]["interval"]): row["id"]
        for row in await api.rows("/prices", type="recurring")
        if row["active"]
    }
    for (plan, interval), cents in PRICES.items():
        if (plan, interval) not in prices:
            made = await api.post(
                "/prices",
                f"seed:price:{plan}:{interval}",
                currency="usd",
                unit_amount=cents,
                recurring={"interval": interval},
                product_data={"name": f"Quillmere {plan.title()} (demo)"},
                metadata={"plan": plan},
            )
            prices[plan, interval] = made["id"]

    async def one(person: Person) -> tuple[str, dict[str, Any]]:
        key = f"seed:{run}:{person.email}"
        months = 12 if person.interval == "year" else 1
        last = today - timedelta(days=person.days_ago)
        first = datetime.combine(add_months(last.date(), -months * (person.periods - 1)), last.time(), UTC)
        clock = await api.post(
            "/test_helpers/test_clocks", f"{key}:clock", frozen_time=int(first.timestamp()), name=CLOCK_NAME
        )
        customer = await api.post(
            "/customers",
            f"{key}:customer",
            name=person.name,
            email=person.email,
            test_clock=clock["id"],
            payment_method=CARD,
            invoice_settings={"default_payment_method": CARD},
        )
        await api.post(
            "/subscriptions",
            f"{key}:subscription",
            customer=customer["id"],
            items=[{"price": prices[person.plan, person.interval]}],
        )
        for number in range(1, person.periods + 1):
            # A renewal is a draft for an hour before it is charged, so the clock stops a little after each one.
            start = datetime.combine(add_months(first.date(), months * number), first.time(), UTC)
            stop = min(start + timedelta(hours=3), today)
            if stop.timestamp() > clock["frozen_time"]:
                clock = await advance(api, clock["id"], f"{key}:advance:{number}", stop)
        if person.doubled:
            newest = (await api.rows("/invoices", customer=customer["id"]))[0]
            await api.post(
                "/payment_intents",
                f"{key}:again",
                amount=PRICES[person.plan, person.interval],
                currency="usd",
                customer=customer["id"],
                payment_method=CARD,
                automatic_payment_methods={"enabled": True, "allow_redirects": "never"},
                off_session=True,
                confirm=True,
                description="The same period, taken a second time",
                metadata={"invoice": newest["id"]},
            )
        return person.email, {"clock": clock["id"], "customer": customer["id"]}

    return dict(await asyncio.gather(*(one(person) for person in PEOPLE)))


async def advance(api: StripeApi, clock: str, key: str, to: datetime) -> dict[str, Any]:
    await api.post(f"/test_helpers/test_clocks/{clock}/advance", key, frozen_time=int(to.timestamp()))
    for _ in range(120):
        state = await api.get(f"/test_helpers/test_clocks/{clock}")
        if state["status"] == "ready":
            return state
        if state["status"] == "internal_failure":
            break
        await asyncio.sleep(1)
    raise RuntimeError(f"The test clock {clock} did not arrive")


def play(home: Path, world_port: int, today: datetime) -> dict[str, Any]:
    """The agent, in processes of its own. Returns the exit codes of the two that were to be killed."""
    env = {**os.environ, "BILLOPS_DB": str(home / "billops.db"), "WORLD_URL": f"http://127.0.0.1:{world_port}"}
    env |= {"LLM_PROVIDER": "offline", "BILLOPS_LEASE_SECONDS": "3"}
    tickets = [
        {
            "id": f"S-{number}",
            "sender": person.email,
            "received_on": today.date().isoformat(),
            "subject": person.subject,
            "body": person.body,
        }
        for number, person in enumerate(PEOPLE, 1)
    ]
    (home / "tickets.json").write_text(json.dumps(tickets), encoding="utf-8")

    def billops(*args: str, crash_at: str = "") -> int:
        extra = {"BILLOPS_CRASH_AT": crash_at} if crash_at else {}
        return subprocess.run([sys.executable, "-m", "billops", *args], env={**env, **extra}).returncode

    def run(ticket: str, crash_at: str = "") -> int:
        return billops("run", str(home / "tickets.json"), "--only", ticket, crash_at=crash_at)

    command = [sys.executable, "-m", "billops", "token", REVIEWER]
    token = subprocess.run(command, env=env, check=True, capture_output=True, text=True).stdout.strip()
    run("S-1")
    run("S-2")
    billops("approve", "S-2", "--token", token, "--amount-cents", "150000", "--note", "Agreed by phone")
    billops("work", "--until-idle")
    codes = [run("S-3", crash_at="execute: POST /refunds answered")]
    billops("work", "--until-idle")
    codes.append(run("S-4", crash_at="execute: POST /subscriptions/plan-change answered"))
    billops("work", "--until-idle")
    run("S-5")
    billops("list")
    return {"killed": codes}


async def look(api: StripeApi, seeded: dict[str, dict[str, Any]], mails: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What Stripe itself says about each customer afterwards."""
    found = []
    for person in PEOPLE:
        customer = seeded[person.email]["customer"]
        refunds = [
            row
            for charge in await api.rows("/charges", customer=customer)
            for row in await api.rows("/refunds", charge=charge["id"])
        ]
        schedules = await api.rows("/subscription_schedules", customer=customer)
        found.append(
            {
                "story": person.story,
                "payments": len(await api.rows("/charges", customer=customer)),
                "refunds": sorted(row["amount"] for row in refunds),
                "refund_status": sorted({row["status"] for row in refunds}),
                "with_our_key": all(row["metadata"].get(KEY) for row in refunds),
                "plan_changes": sum(int(row["metadata"].get(CHANGES, 0)) for row in schedules),
                "phases": [len(row["phases"]) for row in schedules],
                "mails": sum(mail["recipient"] == person.email for mail in mails),
            }
        )
    return found


EXPECTED = [
    {"refunds": [4900], "plan_changes": 0},
    {"refunds": [150_000], "plan_changes": 0},
    {"refunds": [4900], "plan_changes": 0},
    {"refunds": [], "plan_changes": 1},
    {"refunds": [], "plan_changes": 0},
]


def problems(found: list[dict[str, Any]], codes: list[int]) -> list[str]:
    wrong = [
        f"{row['story']}: {name} is {row[name]}, not {value}"
        for row, right in zip(found, EXPECTED, strict=True)
        for name, value in {**right, "mails": 1}.items()
        if row[name] != value
    ]
    wrong += [f"{row['story']}: a refund without our key" for row in found if not row["with_our_key"]]
    return wrong + ([] if codes == [faults.EXIT_CODE] * 2 else [f"The workers to be killed ended with {codes}"])


async def main(args: argparse.Namespace) -> int:
    settings = Settings.load()
    if not settings.stripe_key:
        raise SystemExit("Put a Stripe test key into .env first: STRIPE_TEST_KEY=sk_test_... or rk_test_...")
    api, today = StripeApi(settings.stripe_key, settings.stripe_url), datetime.now(UTC).replace(microsecond=0)
    seeded: dict[str, dict[str, Any]] = {}
    with tempfile.TemporaryDirectory() as name:
        home = Path(name)
        build(home / "world.db")  # only its mail server is used
        world = start_world(home / "world.db", args.world_port)
        try:
            print("Setting up the sandbox. Stripe bills the months one by one, which takes a minute or two", flush=True)
            seeded = await seed(api, str(int(time.time())), today)
            played = play(home, args.world_port, today)
            mails = httpx.get(f"http://127.0.0.1:{args.world_port}/ledger").raise_for_status().json()["mail"]
            found = await look(api, seeded, mails)
        finally:
            world.terminate()
            world.wait(10)
            if not args.keep:
                for row in seeded.values():
                    await api.delete(f"/test_helpers/test_clocks/{row['clock']}")
            await api.close()
    wrong = problems(found, played["killed"])
    for row in found:
        print(json.dumps(row))
    print("\n".join(wrong) or "Every ticket ended as it should, according to Stripe")
    if args.write:
        real = settings.stripe_url == Settings.stripe_url
        report = {"day": today.date().isoformat(), "real_stripe": real, "tickets": found, "wrong": wrong}
        RESULT.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
    return 1 if wrong else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(prog="python -m evals.sandbox")
    parser.add_argument("--keep", action="store_true", help="leave the customers in the sandbox")
    parser.add_argument("--write", action="store_true", help="also into evals/results/stripe.json")
    parser.add_argument("--world-port", type=int, default=8264, help="for the stand-in that takes the mail")
    sys.exit(asyncio.run(main(parser.parse_args())))

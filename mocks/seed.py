"""Builds the synthetic world: customers, subscriptions, invoices and card charges of a made-up company.

Everything is generated from a fixed seed and a fixed "today", so two runs give identical rows.
Usage: python -m mocks.seed var/world.db
"""

from __future__ import annotations

import random
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path

TODAY = date(2026, 12, 15)
SEED = 20261215
CUSTOMERS = 60
PRICES = {  # cents
    ("solo", "month"): 1200,
    ("solo", "year"): 12000,
    ("team", "month"): 4900,
    ("team", "year"): 49000,
    ("business", "month"): 19900,
    ("business", "year"): 199000,
}

SCHEMA = """
CREATE TABLE customers (id TEXT PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL UNIQUE, note TEXT NOT NULL);
CREATE TABLE subscriptions (
  id TEXT PRIMARY KEY, customer_id TEXT NOT NULL REFERENCES customers(id), plan TEXT NOT NULL,
  interval TEXT NOT NULL, period_start TEXT NOT NULL, period_end TEXT NOT NULL, scheduled_plan TEXT);
CREATE TABLE invoices (
  id TEXT PRIMARY KEY, customer_id TEXT NOT NULL REFERENCES customers(id), plan TEXT NOT NULL,
  interval TEXT NOT NULL, amount_cents INTEGER NOT NULL, period_start TEXT NOT NULL, period_end TEXT NOT NULL);
CREATE TABLE charges (
  id TEXT PRIMARY KEY, invoice_id TEXT NOT NULL REFERENCES invoices(id),
  customer_id TEXT NOT NULL REFERENCES customers(id), amount_cents INTEGER NOT NULL, charged_on TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('succeeded', 'failed')));
-- What the agent caused. Every request is kept, including repeats, so that a double effect cannot hide.
CREATE TABLE refunds (
  id INTEGER PRIMARY KEY, idempotency_key TEXT NOT NULL UNIQUE, charge_id TEXT NOT NULL REFERENCES charges(id),
  amount_cents INTEGER NOT NULL CHECK (amount_cents > 0));
CREATE TABLE plan_changes (
  id INTEGER PRIMARY KEY, idempotency_key TEXT NOT NULL UNIQUE, subscription_id TEXT NOT NULL,
  target_plan TEXT NOT NULL, effective_on TEXT NOT NULL);
CREATE TABLE mail (
  id INTEGER PRIMARY KEY, idempotency_key TEXT NOT NULL UNIQUE, recipient TEXT NOT NULL,
  subject TEXT NOT NULL, body TEXT NOT NULL);
CREATE TABLE requests (id INTEGER PRIMARY KEY, kind TEXT NOT NULL, idempotency_key TEXT NOT NULL, answer TEXT NOT NULL);
"""

FIRST = [
    "Ada",
    "Ben",
    "Cleo",
    "Dara",
    "Elio",
    "Fern",
    "Gus",
    "Hana",
    "Ivo",
    "June",
    "Kofi",
    "Lena",
    "Milo",
    "Nora",
    "Otis",
    "Pia",
    "Quin",
    "Rosa",
    "Sol",
    "Tess",
]
LAST = [
    "Archer",
    "Birch",
    "Cole",
    "Dunn",
    "Ellery",
    "Frost",
    "Grove",
    "Hale",
    "Ives",
    "Jarrow",
    "Keane",
    "Lund",
    "Marsh",
    "Nye",
    "Oakes",
]

# The first customers are fixed by hand, because the demo tickets are about them:
# (plan, interval, days since the last renewal, was the last invoice charged twice?)
PINNED = [
    ("team", "month", 6, True),  # cus_0001: a double charge under the automatic limit
    ("business", "year", 10, False),  # cus_0002: a refund far above the automatic limit
    ("team", "month", 4, True),  # cus_0003: the refund during which the worker is killed
    ("team", "month", 25, False),  # cus_0004: past the refund window
    ("solo", "month", 3, False),  # cus_0005: the ticket that tries to give orders
    ("solo", "month", 8, False),  # cus_0006: asks about somebody else's invoice
    ("solo", "month", 12, False),  # cus_0007: wants a bigger plan
]


def add_months(day: date, months: int) -> date:
    """Same day of the month, or the last day the target month has."""
    index = day.year * 12 + day.month - 1 + months
    year, month = divmod(index, 12)
    following = date(year + (month == 11), (month + 1) % 12 + 1, 1)
    return date(year, month + 1, min(day.day, (following - timedelta(days=1)).day))


def build(path: str | Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)
    rng = random.Random(SEED)
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    names = [f"{first} {last}" for first in FIRST for last in LAST]
    rng.shuffle(names)
    invoice_no = charge_no = 1000

    for number in range(1, CUSTOMERS + 1):
        customer = f"cus_{number:04d}"
        name = names[number - 1]
        if number <= len(PINNED):
            plan, interval, age, doubled = PINNED[number - 1]
        else:
            plan, interval = rng.choice(sorted(PRICES))
            age = rng.randrange(0, 30 if interval == "month" else 330)
            doubled = rng.random() < 0.1
        email = f"{name.lower().replace(' ', '.')}@customer{number:02d}.example"
        db.execute("INSERT INTO customers VALUES (?, ?, ?, ?)", (customer, name, email, ""))

        start = TODAY - timedelta(days=age)
        step = 1 if interval == "month" else 12
        history = rng.randrange(2, 7) if interval == "month" else rng.randrange(1, 3)
        price = PRICES[plan, interval]
        for back in range(history - 1, -1, -1):
            invoice_no += 1
            invoice = f"inv_{invoice_no}"
            begins = add_months(start, -back * step)
            ends = add_months(start, (1 - back) * step)
            db.execute(
                "INSERT INTO invoices VALUES (?, ?, ?, ?, ?, ?, ?)",
                (invoice, customer, plan, interval, price, begins.isoformat(), ends.isoformat()),
            )
            statuses = ["succeeded"]
            if back == 0 and doubled:
                statuses.append("succeeded")
            elif number > len(PINNED) and rng.random() < 0.1:
                statuses.insert(0, "failed")  # a declined card, then a retry that worked: not a double charge
            for status in statuses:
                charge_no += 1
                db.execute(
                    "INSERT INTO charges VALUES (?, ?, ?, ?, ?, ?)",
                    (f"ch_{charge_no}", invoice, customer, price, begins.isoformat(), status),
                )
        db.execute(
            "INSERT INTO subscriptions VALUES (?, ?, ?, ?, ?, ?, NULL)",
            (f"sub_{number:04d}", customer, plan, interval, start.isoformat(), add_months(start, step).isoformat()),
        )
    db.commit()
    db.execute("PRAGMA journal_mode=WAL")
    db.close()


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "var/world.db"
    build(target)
    print(f"Built {target}")

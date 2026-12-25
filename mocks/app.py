"""The outside world, on this machine: a billing system, a payment provider and a mail server.

It runs as its own process with its own database, so killing the agent does not touch what it recorded.
It keeps the promises a real payment provider makes about idempotency keys, and nothing more:
the same key with the same request returns the first answer, the same key with another request is refused.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

Key = Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=200)]


class RefundRequest(BaseModel):
    charge_id: str
    amount_cents: int = Field(gt=0)


class PlanChangeRequest(BaseModel):
    target_plan: str
    effective_on: str


class MailRequest(BaseModel):
    recipient: str
    subject: str
    body: str


def create_app(db_path: str) -> FastAPI:
    app = FastAPI(title="Local stand-ins for billing, payments and mail")

    @contextmanager
    def database(write: bool = False) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(db_path, timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.execute("COMMIT")
        finally:
            db.close()  # an open transaction is rolled back

    def rows(db: sqlite3.Connection, sql: str, *args: object) -> list[dict]:
        return [dict(row) for row in db.execute(sql, args)]

    def seen_before(db: sqlite3.Connection, table: str, key: str, request: dict) -> bool:
        """True for a repeat. A key that comes back with a different request is a caller's bug, never a new effect."""
        found = rows(db, f"SELECT * FROM {table} WHERE idempotency_key = ?", key)
        if found and any(found[0][field] != value for field, value in request.items()):
            raise HTTPException(409, "This idempotency key was used for a different request")
        return bool(found)

    def record(kind: str, key: str, answer: str) -> None:
        with database(write=True) as db:
            db.execute("INSERT INTO requests (kind, idempotency_key, answer) VALUES (?, ?, ?)", (kind, key, answer))

    def once(kind: str, table: str, key: str, request: dict, check) -> dict:
        try:
            with database(write=True) as db:
                repeat = seen_before(db, table, key, request)
                if not repeat:
                    check(db)
                    columns = ["idempotency_key", *request]
                    marks = ", ".join("?" * len(columns))
                    db.execute(f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({marks})", (key, *request.values()))
                stored = rows(db, f"SELECT * FROM {table} WHERE idempotency_key = ?", key)[0]
        except HTTPException:
            record(kind, key, "refused")
            raise
        record(kind, key, "repeat" if repeat else "new")
        return {**stored, "repeat": repeat}

    @app.get("/customers")
    def find_customer(email: str) -> list[dict]:
        with database() as db:
            return rows(db, "SELECT id, name, email FROM customers WHERE email = ?", email)

    @app.get("/customers/{customer_id}/account")
    def account(customer_id: str) -> dict:
        with database() as db:
            customer = rows(db, "SELECT * FROM customers WHERE id = ?", customer_id)
            if not customer:
                raise HTTPException(404, "No such customer")
            charges = rows(
                db,
                """SELECT c.*, COALESCE(SUM(r.amount_cents), 0) AS refunded_cents, COUNT(r.id) AS refund_count
                   FROM charges c LEFT JOIN refunds r ON r.charge_id = c.id
                   WHERE c.customer_id = ? GROUP BY c.id ORDER BY c.charged_on, c.id""",
                customer_id,
            )
            return {
                "customer": customer[0],
                "subscription": rows(
                    db,
                    """SELECT s.*, (SELECT COUNT(*) FROM plan_changes p WHERE p.subscription_id = s.id) AS change_count
                       FROM subscriptions s WHERE s.customer_id = ?""",
                    customer_id,
                )[0],
                "invoices": rows(db, "SELECT * FROM invoices WHERE customer_id = ? ORDER BY id", customer_id),
                "charges": charges,
            }

    @app.post("/refunds")
    def refund(body: RefundRequest, key: Key) -> dict:
        def check(db: sqlite3.Connection) -> None:
            charge = rows(db, "SELECT * FROM charges WHERE id = ? AND status = 'succeeded'", body.charge_id)
            if not charge:
                raise HTTPException(404, "No such charge")
            done = rows(
                db, "SELECT COALESCE(SUM(amount_cents), 0) AS n FROM refunds WHERE charge_id = ?", body.charge_id
            )
            if done[0]["n"] + body.amount_cents > charge[0]["amount_cents"]:
                raise HTTPException(422, "Refunds would exceed the charge")

        return once("refund", "refunds", key, body.model_dump(), check)

    @app.post("/subscriptions/{subscription_id}/plan-change")
    def plan_change(subscription_id: str, body: PlanChangeRequest, key: Key) -> dict:
        def check(db: sqlite3.Connection) -> None:
            if not rows(db, "SELECT id FROM subscriptions WHERE id = ?", subscription_id):
                raise HTTPException(404, "No such subscription")
            db.execute("UPDATE subscriptions SET scheduled_plan = ? WHERE id = ?", (body.target_plan, subscription_id))

        request = {"subscription_id": subscription_id, **body.model_dump()}
        return once("plan_change", "plan_changes", key, request, check)

    @app.post("/mail")
    def mail(body: MailRequest, key: Key) -> dict:
        return once("mail", "mail", key, body.model_dump(), lambda db: None)

    @app.get("/ledger")
    def ledger() -> dict:
        """What really happened out here. For the demo and the tests; the agent never calls it."""
        with database() as db:
            tables = ("refunds", "plan_changes", "mail", "requests")
            return {table: rows(db, f"SELECT * FROM {table} ORDER BY id") for table in tables}

    @app.get("/health")
    def health() -> dict:
        return {"ok": True}

    return app


def from_env() -> FastAPI:
    """uvicorn --factory mocks.app:from_env"""
    return create_app(os.environ["WORLD_DB"])

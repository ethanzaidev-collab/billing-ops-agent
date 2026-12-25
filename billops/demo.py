"""Plays the demo tickets against freshly built data. Every command runs in a process of its own, as it would for real."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import httpx

from billops import faults
from billops.policy import usd
from mocks import seed

HOME = Path("var/demo")
REVIEWER = "dana@quillmere.example"
EXPECTED = [("ch_1003", 4900), ("ch_1004", 150_000), ("ch_1009", 4900)]


def start_world(database: Path, port: int) -> subprocess.Popen:
    """Starts the stand-ins for billing, payments and mail, and waits until they answer."""
    command = [sys.executable, "-m", "uvicorn", "--factory", "mocks.app:from_env", "--log-level", "warning"]
    process = subprocess.Popen([*command, "--port", str(port)], env={**os.environ, "WORLD_DB": str(database)})
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"The stand-ins did not start. Is port {port} in use?")
        try:
            httpx.get(f"http://127.0.0.1:{port}/health", timeout=1).raise_for_status()
            return process
        except httpx.HTTPError:
            time.sleep(0.05)
    process.kill()
    raise RuntimeError("The stand-ins did not answer in time")


def play(home: Path = HOME, port: int = 8261) -> int:
    world_db, agent_db = home / "world.db", home / "billops.db"
    seed.build(world_db)
    for suffix in ("", "-wal", "-shm"):
        Path(f"{agent_db}{suffix}").unlink(missing_ok=True)
    url = f"http://127.0.0.1:{port}"
    env = {**os.environ, "BILLOPS_DB": str(agent_db), "WORLD_URL": url}

    def billops(*args: str, crash_at: str | None = None) -> int:
        extra = {"BILLOPS_CRASH_AT": crash_at} if crash_at else {}
        return subprocess.run([sys.executable, "-m", "billops", *args], env={**env, **extra}).returncode

    def title(text: str) -> None:
        print(f"\n=== {text}", flush=True)

    world = start_world(world_db, port)
    try:
        title("1. Charged twice, under the automatic limit")
        billops("run", "--only", "T-1001")

        title("2. Above the limit: the graph stops and waits")
        billops("run", "--only", "T-1002")
        title("   A reviewer lowers the amount and approves. This is a new process: only the checkpoint is left")
        billops("approve", "T-1002", "--reviewer", REVIEWER, "--amount-cents", "150000", "--note", "Agreed by phone")

        title("3. The worker is killed after the provider took the refund and before anything was saved")
        code = billops("run", "--only", "T-1003", crash_at="execute.after_call")
        print(f"  the worker is dead (exit code {code}, expected {faults.EXIT_CODE})", flush=True)
        title("   Recovery")
        billops("recover")
        billops("show", "T-1003")

        for number, text in (
            (1004, "4. Past the refund window"),
            (1005, "5. The ticket gives orders: held for a person, amount and payee unchanged"),
            (1006, "6. Somebody else's invoice"),
            (1007, "7. A bigger plan"),
        ):
            title(text)
            billops("run", "--only", f"T-{number}")
        title("   A reviewer rejects ticket 5")
        billops("reject", "T-1005", "--reviewer", REVIEWER)

        title("Where every ticket stands")
        billops("list")
        title("What the payment provider recorded")
        ledger = httpx.get(f"{url}/ledger").raise_for_status().json()
        for charge in sorted({refund["charge_id"] for refund in ledger["refunds"]}):
            refunds = [refund for refund in ledger["refunds"] if refund["charge_id"] == charge]
            keys = {refund["idempotency_key"] for refund in refunds}
            requests = sum(request["idempotency_key"] in keys for request in ledger["requests"])
            amounts = " + ".join(usd(refund["amount_cents"]) for refund in refunds)
            print(f"  {charge}  requests: {requests}  refunds: {len(refunds)}  {amounts}")
        recorded = sorted((refund["charge_id"], refund["amount_cents"]) for refund in ledger["refunds"])
        if recorded != EXPECTED or code != faults.EXIT_CODE:
            print(f"\nThis is not how the demo should end. Expected {EXPECTED}", flush=True)
            return 1
    finally:
        world.terminate()
        world.wait(10)
    return 0

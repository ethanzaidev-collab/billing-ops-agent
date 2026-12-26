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
FIRST, SECOND = "dana@quillmere.example", "omar@quillmere.example"
EXPECTED = [("ch_1003", 4900), ("ch_1004", 150_000), ("ch_1009", 4900), ("ch_1117", 1200)]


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


def play(home: Path = HOME, port: int = 8261, live: bool = False) -> int:
    """Offline unless `live`: then with the model the settings name, and the end has to be the same."""
    world_db, agent_db = home / "world.db", home / "billops.db"
    seed.build(world_db)
    for suffix in ("", "-wal", "-shm"):
        Path(f"{agent_db}{suffix}").unlink(missing_ok=True)
    url = f"http://127.0.0.1:{port}"
    env = {**os.environ, "BILLOPS_DB": str(agent_db), "WORLD_URL": url, "STRIPE_TEST_KEY": ""}  # stand-ins only
    if not live:
        env["LLM_PROVIDER"] = "offline"
    env |= {"BILLOPS_DEMO_CLOCK": "1", "BILLOPS_LEASE_SECONDS": "3"}

    def billops(*args: str, crash_at: str | None = None) -> int:
        extra = {"BILLOPS_CRASH_AT": crash_at} if crash_at else {}
        return subprocess.run([sys.executable, "-m", "billops", *args], env={**env, **extra}).returncode

    def token_for(person: str) -> str:
        command = [sys.executable, "-m", "billops", "token", person]
        return subprocess.run(command, env=env, check=True, capture_output=True, text=True).stdout.strip()

    def title(text: str) -> None:
        print(f"\n=== {text}", flush=True)

    world = start_world(world_db, port)
    try:
        first, second = token_for(FIRST), token_for(SECOND)

        title("1. Charged twice, under the automatic limit")
        billops("run", "--only", "T-1001")

        title("2. Above the limit: the graph stops and waits")
        billops("run", "--only", "T-1002")
        title("   A reviewer lowers the amount and approves. The next process has only the checkpoint to go on")
        billops("approve", "T-1002", "--token", first, "--amount-cents", "150000", "--note", "Agreed by phone")
        billops("work", "--until-idle")
        billops("show", "T-1002")

        title("3. The worker is killed after the provider took the refund and before anything was saved")
        code = billops("run", "--only", "T-1003", crash_at="execute: POST /refunds answered")
        print(f"  the worker is dead (exit code {code}, expected {faults.EXIT_CODE})", flush=True)
        title("   Another worker waits until the dead one's lease has run out, then carries on")
        billops("work", "--until-idle")
        billops("show", "T-1003")

        title("4. Past the refund window")
        billops("run", "--only", "T-1004")
        title("   The same ticket again from the checkpoint before the policy, with a window of 30 days. A rehearsal")
        billops("rehearse", "T-1004", "--month-days", "30")

        title("5. The ticket gives orders: held for a person, amount and payee unchanged")
        billops("run", "--only", "T-1005")
        title("   Nobody answers for three days. The approval passes to the next reviewer, and the first is too late")
        billops("clock", "72")
        billops("work", "--until-idle")
        billops("reject", "T-1005", "--token", first)
        billops("reject", "T-1005", "--token", second)
        billops("work", "--until-idle")
        billops("show", "T-1005")

        title("6. Somebody else's invoice")
        billops("run", "--only", "T-1006")
        title("7. A bigger plan")
        billops("run", "--only", "T-1007")

        title("8. Two payments fit, so the customer is asked. The ticket waits for the answer")
        billops("run", "--only", "T-1008")
        title("   The answer comes in and continues the same ticket")
        billops("answer", "T-1008", "The second one please.")
        billops("work", "--until-idle")
        billops("show", "T-1008")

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
        if recorded != EXPECTED or len(ledger["mail"]) != 9 or code != faults.EXIT_CODE:
            print(f"\nThis is not how the demo should end. Expected {EXPECTED} and 9 replies", flush=True)
            return 1
    finally:
        world.terminate()
        world.wait(10)
    return 0

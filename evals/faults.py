"""Kills the agent at every moment it can be killed at, and checks what the outside world recorded.

Each scenario first runs undisturbed and writes down every moment it passes: the beginning and end of each node, each
request before it is sent and after it is answered, each checkpoint before and after it is saved, each change of the
queue. Then it runs once per moment and dies there. Requests get a third moment that no code inside the agent can mark:
the request has arrived and been carried out, and the answer is still on its way. There the process gets a SIGKILL from
outside. After each death new processes carry on, and the end has to be the same as without the death: same final state,
and every refund, plan change and mail exactly once.

    python -m evals.faults                                    # SQLite, and PostgreSQL if BILLOPS_TEST_PG_DSN is set
    python -m evals.faults --write                            # also writes evals/results/faults.json and the table

Every phase of every run is a real process, and every run has its own database. The processes are forks of drivers that
have everything loaded, which keeps it fast.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import multiprocessing
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import uvicorn
from fastapi.responses import JSONResponse

from billops import faults
from billops.reviewers import Rota
from billops.runner import Answer, open_runner
from billops.settings import Settings
from mocks import seed
from mocks.app import create_app

PORT = 8262
LEASE_SECONDS = 0.4
RESULTS = Path(__file__).parent / "results"
FIRST, SECOND = Rota.load().reviewers[:2]
Phase = tuple[str, dict[str, Any]]


def decide(reviewer: str, verdict: str, amount_cents: int | None = None) -> Phase:
    return "decide", {"reviewer": reviewer, "verdict": verdict, "amount_cents": amount_cents}


WORK: Phase = ("work", {})
SCENARIOS: dict[str, tuple[str, list[Phase]]] = {
    "Refund, no approval": ("T-1001", [("accept", {}), WORK]),
    "Refund, amount lowered by a reviewer": ("T-1002", [("accept", {}), WORK, decide(FIRST, "approve", 150_000), WORK]),
    "Refund, passed on to the second reviewer": (
        "T-1002",
        [("accept", {}), WORK, ("wait", {"hours": 25}), WORK, decide(SECOND, "approve"), WORK],
    ),
    "Suspicious ticket, rejected": ("T-1005", [("accept", {}), WORK, decide(FIRST, "reject"), WORK]),
    "Plan change": ("T-1007", [("accept", {}), WORK]),
    "Turned down under the policy": ("T-1004", [("accept", {}), WORK]),
    "Customer asked, answers, refund": (
        "T-1008",
        [("accept", {}), WORK, ("answer", {"text": "The second one please."}), WORK],
    ),
    "Customer asked, never answers": ("T-1008", [("accept", {}), WORK, ("wait", {"hours": 8 * 24}), WORK]),
}


# The agent, in a process of its own ----------------------------------------------------------------------------------


def run_phase(phase: Phase, ticket_id: str, database: str, url: str, crash_at: str, trace: str, out: str) -> None:
    os.environ.update(BILLOPS_CRASH_AT=crash_at, BILLOPS_FAULT_TRACE=trace)
    settings = Settings(database=database, world_url=url, lease_seconds=LEASE_SECONDS, demo_clock=True)
    kind, args = phase

    async def go() -> dict[str, Any] | None:
        from billops.__main__ import load_tickets

        async with open_runner(settings) as runner:
            if kind == "accept":
                await runner.accept(next(ticket for ticket in load_tickets() if ticket.id == ticket_id))
            elif kind == "work":
                await runner.drain()
            elif kind == "wait":
                await runner.store.set_setting("clock_offset_seconds", str(args["hours"] * 3600))
            elif kind == "decide":
                question = (await runner.snapshot(ticket_id)).interrupts[0].value
                await runner.decide(ticket_id, proposal=question["proposal"], **args)
            elif kind == "answer":
                sender = json.loads((await runner.known(ticket_id))["content"])["sender"]
                written = Answer(id="A-1", sender=sender, received_on="2026-12-16", body=args["text"])
                await runner.answer(ticket_id, written)
            elif kind == "look":
                snapshot = await runner.snapshot(ticket_id)
                row = await runner.store.ticket(ticket_id)
                return {
                    "values": snapshot.values,
                    "next": list(snapshot.next),
                    "queue": row["queue"],
                    "last_error": row["last_error"],
                }
        return None

    result = asyncio.run(go())
    if out:
        Path(out).write_text(json.dumps(result))


def in_a_process(*args: Any, out: str = "", held: Callable[[], bool] | None = None) -> int:
    """Runs one phase in a fork. With `held`, the fork gets a SIGKILL as soon as that turns true. Returns the exit code."""
    pid = os.fork()
    if pid == 0:
        try:
            run_phase(*args, out)
            os._exit(0)
        except BaseException:
            traceback.print_exc()
            os._exit(1)
    deadline = time.monotonic() + 60
    while True:
        done, status = os.waitpid(pid, os.WNOHANG)
        if done:
            return os.waitstatus_to_exitcode(status)
        if held is not None and held():
            os.kill(pid, signal.SIGKILL)
            held = None
        if time.monotonic() > deadline:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
            raise RuntimeError(f"Still running after a minute: {args[0]}")
        time.sleep(0.003)


# The outside world, one for each run, behind one port ----------------------------------------------------------------


class Worlds:
    """/<name>/... is a world of its own. /<name>/hold and /<name>/held control what happens to one of its answers."""

    def __init__(self, home: Path):
        self.home, self.apps = home, {}
        self.holds: dict[str, dict[str, Any]] = {}
        seed.build(home / "fresh.db")

    def app(self, name: str) -> Any:
        if name not in self.apps:
            shutil.copy(self.home / "fresh.db", self.home / f"{name}.db")
            self.apps[name] = create_app(str(self.home / f"{name}.db"))
        return self.apps[name]

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        _, name, path = scope["path"].split("/", 2)
        hold = self.holds.get(name)
        if path == "hold":
            query = parse_qs(scope["query_string"].decode())
            self.holds[name] = {"call": query["call"][0], "left": int(query["number"][0]), "held": False}
            return await JSONResponse(True)(scope, receive, send)
        if path == "held":
            return await JSONResponse(hold["held"])(scope, receive, send)

        messages: list[dict] = []

        async def collect(message: dict) -> None:
            messages.append(message)

        inner = {**scope, "path": f"/{path}", "raw_path": f"/{path}".encode(), "root_path": ""}
        await self.app(name)(inner, receive, collect)
        if hold and call_name(scope["method"], f"/{path}") == hold["call"]:
            hold["left"] -= 1
            if hold["left"] == 0:
                # Carried out. The answer stays here until the agent is dead, so it is never heard.
                hold["held"] = True
                await receive()
                while (await receive())["type"] != "http.disconnect":
                    pass
        for message in messages:
            await send(message)


def call_name(method: str, path: str) -> str:
    return f"{method} " + re.sub(r"/[^/]*_\d+", "", path)


# One run of a scenario -----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Death:
    phase: int
    moment: str  # a label of billops.faults, or a call and its number for the SIGKILL from outside
    in_flight: bool = False


class Harness:
    """Plays runs one after the other. Each driver process has one."""

    def __init__(self, home: str, postgres: str, template: str = ""):
        self.home, self.postgres, self.template = Path(home), postgres, template
        self.url = f"http://127.0.0.1:{PORT}"

    def prepare_postgres(self) -> None:
        """An empty database with all tables, to be copied for each run."""
        self.template = f"faults_template_{uuid.uuid4().hex[:8]}"
        self.admin(f"CREATE DATABASE {self.template}")
        if in_a_process(WORK, "T-1001", self._postgres_url(self.template), self.url, "", "") != 0:
            raise RuntimeError("The tables could not be created")

    def _postgres_url(self, name: str) -> str:
        return f"{self.postgres.rsplit('/', 1)[0]}/{name}"

    def admin(self, statement: str) -> None:
        import psycopg

        with psycopg.connect(self.postgres, autocommit=True) as admin:
            admin.execute(statement)

    def play(self, scenario: str, backend: str, death: Death | None = None) -> dict[str, Any]:
        """The end of the run: final state, effects, and the moments that were passed in each phase."""
        ticket_id, phases = SCENARIOS[scenario]
        world = uuid.uuid4().hex
        name = f"faults_{world}"
        if backend == "PostgreSQL":
            for attempt in range(50):  # copying a template fails while another copy is being made
                try:
                    self.admin(f"CREATE DATABASE {name} TEMPLATE {self.template}")
                    break
                except Exception:
                    if attempt == 49:
                        raise
                    time.sleep(0.05)
            database = self._postgres_url(name)
        else:
            database = str(self.home / f"{name}.agent.db")
        url = f"{self.url}/{world}"
        moments: list[list[str]] = []
        try:
            for number, phase in enumerate(phases):
                trace = self.home / f"{name}.{number}.trace"
                dies = death is not None and death.phase == number
                if dies and death.in_flight:
                    call, _, count = death.moment.rpartition("#")
                    httpx.get(f"{url}/hold", params={"call": call, "number": count}).raise_for_status()

                    def held() -> bool:
                        return httpx.get(f"{url}/held").json()

                    code = in_a_process(phase, ticket_id, database, url, "", "", held=held)
                    expected = -signal.SIGKILL
                else:
                    crash_at = death.moment if dies else ""
                    code = in_a_process(phase, ticket_id, database, url, crash_at, "" if death else str(trace))
                    expected = faults.EXIT_CODE if dies else 0
                if code != expected:
                    raise RuntimeError(f"Phase {number} ended with {code} instead of {expected}")
                if dies:
                    code = in_a_process(WORK, ticket_id, database, url, "", "")
                    if code != 0:
                        raise RuntimeError(f"The recovery ended with {code}")
                moments.append(trace.read_text().split("\n")[:-1] if trace.exists() else [])
            look = self.home / f"{name}.look"
            if in_a_process(("look", {}), ticket_id, database, url, "", "", out=str(look)) != 0:
                raise RuntimeError("The result could not be read")
            seen = json.loads(look.read_text())
            ledger = httpx.get(f"{url}/ledger", timeout=30).json()
        finally:
            if backend == "PostgreSQL":
                self.admin(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        return {
            "state": comparable(seen),
            "effects": effects(ledger),
            "requests": ledger["requests"],
            "moments": moments,
        }


def comparable(seen: dict[str, Any]) -> dict[str, Any]:
    """The state without the times, and without the remark that a request had been made before."""
    values = {**seen["values"], "asked_at": None}
    values["steps"] = [
        {**step, "at": None, "what": re.sub(r" \(it had been recorded before.*\)$", "", step["what"])}
        for step in values["steps"]
    ]
    return {**seen, "values": values}


def effects(ledger: dict[str, list[dict]]) -> dict[str, list[dict]]:
    return {table: ledger[table] for table in ("refunds", "plan_changes", "mail")}


def deaths_of(moments: list[list[str]]) -> list[Death]:
    """Every moment that was passed, and for every request also the one while its answer is on the way."""
    deaths = []
    for phase, labels in enumerate(moments):
        calls: Counter[str] = Counter()
        for label in labels:
            deaths.append(Death(phase, label))
            if match := re.fullmatch(r"\w+: (.*) about to be sent#\d+", label):
                calls[match[1]] += 1
                deaths.append(Death(phase, f"{match[1]}#{calls[match[1]]}", in_flight=True))
    return deaths


KINDS = (
    ("In the queue: ticket or answer stored, claimed, put down", ("ticket", "answer")),
    ("Beginning or end of a node", ("begins", "ends")),
    ("Request about to be sent", ("about to be sent",)),
    ("Request carried out, answer on its way", ()),
    ("Answer received, nothing saved", ("answered",)),
    ("Before or after saving", ("saved",)),
)


def kind_of(death: Death) -> str:
    if death.in_flight:
        return KINDS[3][0]
    label = death.moment.rpartition("#")[0]
    return next(kind for kind, marks in KINDS if any(label.startswith(m) or label.endswith(m) for m in marks))


_harness: Harness


def _set_up(home: str, postgres: str, template: str) -> None:
    global _harness
    _harness = Harness(home, postgres, template)


def _baseline(pair: tuple[str, str]) -> dict[str, Any]:
    return _harness.play(*pair)


def _check(job: tuple[str, str, Death, dict[str, Any]]) -> dict[str, Any]:
    scenario, backend, death, baseline = job
    problem, repeats = "", 0
    try:
        end = _harness.play(scenario, backend, death)
        repeats = sum(request["answer"] == "repeat" for request in end["requests"])
        problem = next((f"{part} differ" for part in ("effects", "state") if end[part] != baseline[part]), "")
    except Exception as error:
        problem = f"{type(error).__name__}: {error}"
    cell = {"scenario": scenario, "database": backend, "phase": death.phase, "moment": death.moment}
    return {**cell, "kind": kind_of(death), "repeated_requests": repeats, "problem": problem}


def run(postgres: str, at_once: int, only: str = "") -> dict[str, Any]:
    backends = ["SQLite", *(["PostgreSQL"] if postgres else [])]
    with tempfile.TemporaryDirectory() as home:
        command = [sys.executable, "-m", "evals.faults", "--serve-worlds", home]
        worlds = subprocess.Popen(command)
        harness = Harness(home, postgres)
        try:
            for _ in range(400):
                with contextlib.suppress(httpx.HTTPError):
                    httpx.get(f"{harness.url}/hello/health").raise_for_status()
                    break
                time.sleep(0.05)
            if postgres:
                harness.prepare_postgres()
            context = multiprocessing.get_context("spawn")  # drivers must start without threads, since they fork
            with ProcessPoolExecutor(at_once, context, _set_up, (home, postgres, harness.template)) as pool:
                pairs = [(scenario, backend) for scenario in SCENARIOS for backend in backends if only in scenario]
                baselines = dict(zip(pairs, pool.map(_baseline, pairs), strict=True))
                jobs = [
                    (*pair, death, {part: baselines[pair][part] for part in ("effects", "state")})
                    for pair in pairs
                    for death in deaths_of(baselines[pair]["moments"])
                ]
                cells = list(pool.map(_check, jobs))
        finally:
            worlds.terminate()
            worlds.wait(10)
            if harness.template:
                harness.admin(f"DROP DATABASE IF EXISTS {harness.template} WITH (FORCE)")
    return {"databases": backends, "cells": cells}


def table(report: dict[str, Any]) -> str:
    """Kills with the right end of all kills: first by the kind of moment, then by scenario. All databases together."""

    def count(cells: list[dict]) -> str:
        return f"| {sum(not cell['problem'] for cell in cells):,} | {len(cells):,} |"

    cells = report["cells"]
    lines = ["| Killed at | Right end | Kills |", "|---|---:|---:|"]
    lines += [f"| {kind} {count([cell for cell in cells if cell['kind'] == kind])}" for kind, _ in KINDS]
    lines += [f"| **All** {count(cells)}", "", "| Scenario | Right end | Kills |", "|---|---:|---:|"]
    for scenario in dict.fromkeys(cell["scenario"] for cell in cells):
        lines.append(f"| {scenario} {count([cell for cell in cells if cell['scenario'] == scenario])}")
    return "\n".join(lines)


def put_into_readme(report: dict[str, Any], readme: Path = Path(__file__).parent.parent / "README.md") -> str:
    """The table and the sentence below it are written by the program, so that they are always those of the last run."""
    cells = report["cells"]
    repeats = sum(cell["repeated_requests"] > 0 for cell in cells)
    block = (
        f"{table(report)}\n\nIn {repeats} of the {len(cells):,} runs a request had to be sent again. "
        "The provider answered it and did nothing twice."
    )
    start, end = "<!-- faults: start -->\n", "\n<!-- faults: end -->"
    before, rest = readme.read_text(encoding="utf-8").split(start)
    text = f"{before}{start}{block}{end}{rest.split(end)[1]}"
    readme.write_text(text, encoding="utf-8")
    return text


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--serve-worlds", metavar="DIRECTORY", help=argparse.SUPPRESS)
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--only", default="", help="part of a scenario's name")
    parser.add_argument("--at-once", type=int, default=min(16, (os.cpu_count() or 2) * 2))
    args = parser.parse_args()
    if args.serve_worlds:
        uvicorn.run(Worlds(Path(args.serve_worlds)), port=PORT, log_level="critical", lifespan="off")
        return 0
    began = time.monotonic()
    os.environ["STRIPE_TEST_KEY"] = ""  # the stand-ins only
    report = run(os.environ.get("BILLOPS_TEST_PG_DSN", ""), args.at_once, args.only)
    failed = [cell for cell in report["cells"] if cell["problem"]]
    print(table(report))
    repeats = sum(cell["repeated_requests"] > 0 for cell in report["cells"])
    print(f"\n{len(report['cells'])} deaths on {' and '.join(report['databases'])}, {len(failed)} with a wrong end.")
    print(f"In {repeats} of them a request had to be sent again. {time.monotonic() - began:.0f} s.")
    for cell in failed[:40]:
        print(
            f"FAILED {cell['scenario']} / {cell['database']} / phase {cell['phase']} / {cell['moment']}: {cell['problem']}"
        )
    if args.write:
        RESULTS.mkdir(exist_ok=True)
        (RESULTS / "faults.json").write_text(json.dumps(report, indent=1) + "\n")
        put_into_readme(report)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

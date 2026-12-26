"""Command line. `python -m billops --help` lists the commands."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import signal
import sys
import uuid
from datetime import timedelta
from pathlib import Path

from billops import rehearsal
from billops.policy import usd
from billops.runner import Answer, NotAccepted, Runner, Ticket, open_runner
from billops.settings import ROOT

TICKETS = ROOT / "config" / "demo_tickets.json"


def load_tickets(path: Path = TICKETS) -> list[Ticket]:
    return [Ticket.model_validate(item) for item in json.loads(path.read_text(encoding="utf-8"))]


def print_steps(steps: list[dict]) -> None:
    for step in steps:
        print(f"  {step['by']:<6}  {step['node']:<17}  {step['what']}")
        for line in step.get("basis", []):
            print(f"{'':29}{line}")


async def print_timeline(runner: Runner, ticket_id: str) -> None:
    row = await runner.known(ticket_id)
    snapshot = await runner.snapshot(ticket_id)
    print_steps(snapshot.values.get("steps", []))
    for question in snapshot.interrupts:
        if question.value["kind"] == "answer":
            print(f"  WAITING for the customer's answer, for {question.value['wait_days']} days at most")
            continue
        print(f"  WAITING for {question.value['reviewer']}: {question.value['action']}")
        for reason in question.value["reasons"]:
            print(f"{'':29}{reason}")
    for answer in snapshot.values.get("answers", []):
        print(f"  The customer answered: {answer['body']}")
    if row["queue"] == "failed":
        print(f"  FAILED: {row['last_error']}")
    if snapshot.values.get("reply"):
        print("\n" + "\n".join(f"  | {line}" for line in snapshot.values["reply"].splitlines()))


async def print_list(runner: Runner) -> None:
    from billops.api import overview

    for row in map(overview, await runner.store.tickets()):
        extra = f"with {row['waiting_for']}" if row["waiting_for"] else ""
        if row["refunded_cents"]:
            extra = f"refunded {usd(row['refunded_cents'])}"
        print(f"{row['id']:<8}{row['status']:<9}{row['situation']:<18}{extra}{row['last_error']}")


async def print_rehearsal(runner: Runner, args: argparse.Namespace) -> None:
    past = [rehearsal.outline(snapshot) for snapshot in await rehearsal.history(runner, args.id)]
    start = [point for point in past if point["next"] == [args.before]]
    if not start:
        raise NotAccepted(f"Ticket {args.id} was never about to run {args.before}")
    changes = rehearsal.PolicyChanges(
        auto_refund_limit_cents=args.limit_cents, refund_window_month_days=args.month_days
    )
    done = await rehearsal.rehearse(runner, args.id, start[-1]["checkpoint_id"], changes, "command line", args.assume)
    print_steps(done["steps"])
    print(f"\n  {'':<16}{'as it was':<24}rehearsal")
    for name in ("status", "situation", "needs_approval", "refunded_cents"):
        print(f"  {name:<16}{done['original'][name]!s:<24}{done['rehearsal'][name]}")


async def main(args: argparse.Namespace) -> None:
    async with open_runner() as runner:
        match args.command:
            case "run":
                for ticket in load_tickets(args.file):
                    if args.only and ticket.id != args.only:
                        continue
                    print(f"\n{ticket.id}  {ticket.subject}")
                    await runner.submit(ticket)
                    await print_timeline(runner, ticket.id)
            case "work":
                if args.until_idle:
                    await runner.drain()
                    return
                stop = asyncio.Event()
                for name in (signal.SIGINT, signal.SIGTERM):
                    with contextlib.suppress(NotImplementedError):
                        asyncio.get_running_loop().add_signal_handler(name, stop.set)
                await runner.work(stop)
            case "list":
                await print_list(runner)
            case "show":
                await print_timeline(runner, args.id)
            case "approve" | "reject":
                person = await runner.who_is(args.token)
                if person is None or person["role"] != "reviewer":
                    raise NotAccepted("That is not a reviewer's token. `token` issues one.")
                snapshot = await runner.snapshot(args.id)
                waiting = await runner.status(args.id) == "waiting"
                proposal = snapshot.interrupts[0].value["proposal"] if waiting else "-" * 16
                amount = getattr(args, "amount_cents", None)
                await runner.decide(args.id, person["person"], args.command, proposal, amount, args.note)
                print(f"{args.id}: stored. A worker carries on from here.")
            case "answer":
                sender = json.loads((await runner.known(args.id))["content"])["sender"]
                day = runner.clock.now().date().isoformat()
                written = Answer(id=f"A-{uuid.uuid4().hex[:12]}", sender=sender, received_on=day, body=args.text)
                await runner.answer(args.id, written)
                print(f"{args.id}: answer stored. A worker carries on from here.")
            case "retry":
                await runner.retry(args.id, "command line")
            case "rehearse":
                await print_rehearsal(runner, args)
            case "token":
                print(await runner.issue_token(args.person, args.role))
            case "revoke":
                print(f"{await runner.store.revoke_tokens(args.person.strip().lower())} token(s) revoked")
            case "forget":
                print(f"{await runner.forget(args.email)} ticket(s) erased")
            case "clock":
                if not runner.demo_clock:
                    raise NotAccepted("The clock can only be moved with BILLOPS_DEMO_CLOCK=1")
                before = float(await runner.store.setting("clock_offset_seconds", "0"))
                moved = before + timedelta(hours=args.hours).total_seconds()
                await runner.store.set_setting("clock_offset_seconds", str(moved))
                print(f"The clock is {timedelta(seconds=moved)} ahead")


def parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m billops")
    commands = parser.add_subparsers(dest="command", required=True)
    demo = commands.add_parser("demo", help="play the demo tickets from start to end, including a killed worker")
    demo.add_argument("--live", action="store_true", help="with the model from the settings, not the offline stand-in")
    playground = commands.add_parser(
        "playground", help="everything in the browser, with fresh data and a worker to kill"
    )
    playground.add_argument("--port", type=int, default=8260)
    playground.add_argument("--world-port", type=int, default=8261, help="for the stand-ins of billing, payments, mail")
    playground.add_argument(
        "--home", type=Path, default=Path("var/playground"), help="where the data goes; overwritten"
    )
    plan = commands.add_parser(
        "chatgpt", help="sign in to try the agent on your own ChatGPT plan: login, status, logout"
    )
    plan.add_argument("rest", nargs=argparse.REMAINDER)
    serve = commands.add_parser("serve", help="the HTTP interface, on this machine only")
    serve.add_argument("--port", type=int, default=8260)
    work = commands.add_parser("work", help="a worker; start as many as you like")
    work.add_argument("--until-idle", action="store_true", help="stop when nothing is left to do")
    run = commands.add_parser("run", help="take in tickets from a JSON file and work on them right away")
    run.add_argument("file", type=Path, nargs="?", default=TICKETS)
    run.add_argument("--only", metavar="ID")
    commands.add_parser("list", help="all tickets and where they stand")
    commands.add_parser("show", help="the timeline of one ticket").add_argument("id")
    for name in ("approve", "reject"):
        command = commands.add_parser(name, help=f"{name} the proposal a ticket is waiting on")
        command.add_argument("id")
        command.add_argument("--token", default=os.environ.get("BILLOPS_TOKEN", ""), help="or set BILLOPS_TOKEN")
        command.add_argument("--note", default="")
        if name == "approve":
            command.add_argument("--amount-cents", type=int, help="refund less than proposed")
    answer = commands.add_parser("answer", help="hand in the customer's answer to a question, as their mail would")
    answer.add_argument("id")
    answer.add_argument("text")
    commands.add_parser("retry", help="give a failed ticket another try").add_argument("id")
    rehearse = commands.add_parser("rehearse", help="run a ticket again under another policy; nothing is carried out")
    rehearse.add_argument("id")
    rehearse.add_argument("--before", default="apply_policy", metavar="NODE", help="where to start (apply_policy)")
    rehearse.add_argument("--limit-cents", type=int, help="another automatic refund limit")
    rehearse.add_argument("--month-days", type=int, help="another refund window for monthly plans")
    rehearse.add_argument("--assume", choices=("approve", "reject"), help="the answer if an approval is needed")
    token = commands.add_parser("token", help="issue an access token; it is shown once")
    token.add_argument("person")
    token.add_argument("--role", choices=("reviewer", "intake"), default="reviewer")
    commands.add_parser("revoke", help="revoke every token of a person").add_argument("person")
    commands.add_parser("forget", help="erase all tickets of a customer").add_argument("email")
    commands.add_parser("clock", help="move the demo clock forward").add_argument("hours", type=float)
    return parser.parse_args(argv)


def start(arguments: argparse.Namespace) -> None:
    if arguments.command == "demo":
        from billops.demo import play

        sys.exit(play(live=arguments.live))
    if arguments.command == "playground":
        from billops.playground import run

        run(arguments.home, arguments.port, arguments.world_port)
        return
    if arguments.command == "chatgpt":
        from billops import chatgpt_plan

        sys.exit(chatgpt_plan.main(arguments.rest))
    if arguments.command == "serve":
        import uvicorn

        from billops.settings import Settings

        settings = Settings.load()
        if settings.provider == "chatgpt":
            sys.exit(
                "A ChatGPT plan serves the person who signed in, on their own machine. This service is for a team and "
                "its customers, so it does not start on one. Use an API key, or try the plan in the playground."
            )

        from billops.api import create_app

        uvicorn.run(create_app(hosts=settings.allowed_hosts), host="127.0.0.1", port=arguments.port)
        return
    try:
        asyncio.run(main(arguments))
    except NotAccepted as problem:
        sys.exit(f"Not accepted: {problem}")


if __name__ == "__main__":
    start(parse(sys.argv[1:]))

"""Command line: python -m billops demo | run FILE | list | show ID | approve ID | reject ID | recover"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from billops.graph import ApprovalAnswer
from billops.policy import usd
from billops.runner import NotAccepted, Runner, Ticket, open_runner

TICKETS = Path(__file__).resolve().parent.parent / "config" / "demo_tickets.json"


def load_tickets(path: Path = TICKETS) -> list[Ticket]:
    return [Ticket.model_validate(item) for item in json.loads(path.read_text(encoding="utf-8"))]


async def print_timeline(runner: Runner, ticket_id: str) -> None:
    snapshot = await runner.snapshot(ticket_id)
    for step in snapshot.values.get("steps", []):
        print(f"  {step['by']:<6}  {step['node']:<17}  {step['what']}")
        for line in step.get("basis", []):
            print(f"{'':29}{line}")
    for pending in snapshot.interrupts:
        print(f"  WAITING for approval: {pending.value['action']}")
        for reason in pending.value["reasons"]:
            print(f"{'':29}{reason}")
    if snapshot.values.get("reply"):
        print("\n" + "\n".join(f"  | {line}" for line in snapshot.values["reply"].splitlines()))


async def answer(runner: Runner, args: argparse.Namespace) -> str:
    snapshot = await runner.snapshot(args.id)
    if not snapshot.interrupts:
        raise NotAccepted(f"Ticket {args.id} is not waiting for an approval")
    reply = ApprovalAnswer(
        verdict="approve" if args.command == "approve" else "reject",
        reviewer=args.reviewer,
        proposal=snapshot.interrupts[0].value["proposal"],
        amount_cents=getattr(args, "amount_cents", None),
        note=args.note,
    )
    return await runner.answer(args.id, reply)


async def main(args: argparse.Namespace) -> None:
    async with open_runner() as runner:
        if args.command == "run":
            for ticket in load_tickets(args.file):
                if args.only and ticket.id != args.only:
                    continue
                print(f"\n{ticket.id}  {ticket.subject}")
                await runner.submit(ticket)
                await print_timeline(runner, ticket.id)
        elif args.command == "list":
            for ticket_id in await runner.ticket_ids():
                values = (await runner.snapshot(ticket_id)).values
                paid = (values.get("result") or {}).get("amount_cents")
                refunded = f"refunded {usd(paid)}" if paid else ""
                print(f"{ticket_id:<8}{await runner.status(ticket_id):<9}{values.get('situation', ''):<18}{refunded}")
        elif args.command == "show":
            await print_timeline(runner, args.id)
        elif args.command == "recover":
            for ticket_id, status in (await runner.recover()).items():
                print(f"{ticket_id}: {status}")
        else:
            print(f"{args.id}: {await answer(runner, args)}")
            await print_timeline(runner, args.id)


def parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m billops")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("demo", help="play the demo tickets from start to end, including a killed worker")
    run = commands.add_parser("run", help="take in tickets from a JSON file and work on them")
    run.add_argument("file", type=Path, nargs="?", default=TICKETS)
    run.add_argument("--only", metavar="ID")
    commands.add_parser("list", help="all tickets and where they stand")
    commands.add_parser("recover", help="continue every ticket a dead worker left behind")
    commands.add_parser("show", help="the timeline of one ticket").add_argument("id")
    for name in ("approve", "reject"):
        command = commands.add_parser(name, help=f"{name} the proposal a ticket is waiting on")
        command.add_argument("id")
        command.add_argument("--reviewer", required=True, metavar="EMAIL")
        command.add_argument("--note", default="")
        if name == "approve":
            command.add_argument("--amount-cents", type=int, help="refund less than proposed")
    return parser.parse_args(argv)


if __name__ == "__main__":
    arguments = parse(sys.argv[1:])
    if arguments.command == "demo":
        from billops.demo import play

        sys.exit(play())
    try:
        asyncio.run(main(arguments))
    except NotAccepted as problem:
        sys.exit(f"Not accepted: {problem}")

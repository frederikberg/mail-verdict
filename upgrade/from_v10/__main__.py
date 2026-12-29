"""
The commands, in the order of an upgrade (docs/upgrading.md):

    python -m upgrade.from_v10 plan
    python -m upgrade.from_v10 keys --keys-file KEYS [--agent-subject SUBJECT]
    python -m upgrade.from_v10 copy --keys-file KEYS
    python -m upgrade.from_v10 check --keys-file KEYS
    python -m upgrade.from_v10 one TABLE ID --keys-file KEYS

`plan` writes nothing. Addresses and keys are read from the environment
(settings.py); what is printed are names, ids and counts, never content.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path

from mail_verdict_keeper.memory import harden

from mail_verdict.auth.principal import OWNER_USER_ID
from upgrade.from_v10 import check as checking
from upgrade.from_v10.agreements import NotAgreed, in_use
from upgrade.from_v10.copying import Copy, Refused
from upgrade.from_v10.estimate import estimate
from upgrade.from_v10.people import KeysDoNotOpen, KeysFile, People
from upgrade.from_v10.plan import BY_NAME, NEW_ONLY, TABLES
from upgrade.from_v10.settings import Missing, New, Old
from upgrade.from_v10.source import DoesNotOpen, NotTheOldVersion, Source
from upgrade.from_v10.trial import refused_rows


def say(line: str) -> None:
    """One line of progress."""
    print(line, flush=True)


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m upgrade.from_v10",
        description="Carry MailVerdict 10.9 with PostIMAP 1.13 into version 11's database.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("plan", help="say what a run would do; writes nothing")
    for name, text in (
        ("keys", "make everybody's keys and write the owner's to the keys file"),
        ("copy", "copy what is not there yet; can be stopped and started again"),
        ("check", "compare both databases item by item"),
        ("one", "copy the rows of one table that have one id, e.g. a single order"),
    ):
        command = commands.add_parser(name, help=text)
        where = command.add_mutually_exclusive_group(required=True)
        where.add_argument("--keys-file", type=Path, help="created for you alone if missing")
        where.add_argument("--keys-fd", type=int, help="an open, readable and writable file")
        if name == "keys":
            command.add_argument(
                "--agent-subject",
                help="an access key of the owner's with full access: it gets an agent key",
            )
        if name == "one":
            command.add_argument("table", choices=sorted(
                t.name for t in TABLES if t.how == "moved" and t.model is not None
                and not t.owner
            ))
            command.add_argument("column", help="the column to look at, e.g. id")
            command.add_argument("value")
    return parser.parse_args()


async def _plan(copy: Copy, source: Source) -> int:
    revision, contract, release = await source.versions()
    say(f"old database: revision {revision}, PostIMAP {release} (contract {contract})")
    sizes = {
        row["name"]: (row["rows"], row["bytes"])
        for row in await source.all(
            "SELECT c.relname AS name, c.reltuples::bigint AS rows, "
            "pg_total_relation_size(c.oid) AS bytes FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public' AND c.relkind = 'r'"
        )
    }
    say(f"{'table':32} {'':8} {'rows':>9} {'MB':>8}  what happens")
    for table in TABLES:
        if table.name not in sizes:
            continue
        rows = await source.value(f'SELECT count(*) FROM "{table.name}"')
        megabytes = sizes[table.name][1] / 1_000_000
        say(f"{table.name:32} {table.how:8} {rows:>9} {megabytes:>8.1f}  {table.why}")
    say("")
    for name, start in NEW_ONLY.items():
        say(f"{name:32} new      {start}")
    say("")
    for line in await in_use(source):
        say(line)
    say(await estimate(source))
    under_way = await source.value(
        "SELECT count(*) FROM glacier_messages WHERE state NOT IN ('glaciered', 'restored', "
        "'expunged')"
    )
    if under_way:
        say(f"{under_way} archived mails are in the middle of leaving the mail server or "
            "of returning to it; they are moved as they stand and the new version goes on")
    problems = await copy.problems()
    for problem in problems:
        say(f"IN THE WAY: {problem}")
    if not await copy.has_new_tables():
        return 1
    say("trying every row against the rules of the new database; nothing of it stays there")
    started = time.monotonic()
    tried, refused = await refused_rows(copy)
    say(f"tried {tried} rows in {time.monotonic() - started:.0f} s")
    for problem in refused:
        say(f"IN THE WAY: {problem}")
    problems += refused
    if not problems:
        say("nothing is in the way of a run")
    return 1 if problems else 0


async def _run(args: argparse.Namespace) -> int:
    old, new = Old.from_environment(), New.from_environment()
    source = await Source.open(old.url, old.postimap_key, old.server_key)
    try:
        await source.versions()
        async with People.open(new) as people:
            copy = Copy(source, people, new, say)
            try:
                if args.command == "plan":
                    return await _plan(copy, source)
                file = KeysFile.at(args.keys_file, args.keys_fd)
                if args.command == "check":
                    await people.unlock(file, OWNER_USER_ID)
                    return await checking.run(source, people, say)
                if args.command == "one":
                    # Beside the running new version: rows of the server's own
                    # tables, which no trigger watches.
                    await people.unlock(file, OWNER_USER_ID)
                    await copy.table(BY_NAME[args.table], only=(args.column, args.value))
                    say(f"{args.table}: {copy.counted[args.table].written} written")
                    return 0
                if problems := await copy.problems():
                    for problem in problems:
                        say(f"IN THE WAY: {problem}")
                    return 1
                started = time.monotonic()
                if args.command == "keys":
                    await copy.make_keys(file, args.agent_subject)
                    return 0
                await people.unlock(file, OWNER_USER_ID)
                await copy.run()
                say(f"copied in {time.monotonic() - started:.0f} s")
                return 0
            finally:
                await copy.close()
    finally:
        await source.close()


def main() -> int:
    """Run one command; the exit status is 0 only when it did all it was asked."""
    args = _arguments()
    harden()
    try:
        return asyncio.run(_run(args))
    except (
        Missing, NotTheOldVersion, Refused, KeysDoNotOpen, DoesNotOpen, NotAgreed,
    ) as problem:
        say(f"STOPPED: {problem}")
        return 2


if __name__ == "__main__":
    sys.exit(main())

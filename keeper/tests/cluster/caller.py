"""What runs in the cluster test's caller pods. Not a test module.

As the app (CALLER=app) it shows its key, creates a person and asks for that person's keys
every two seconds. As a thief (CALLER=thief) it asks the app's question with the app's stolen
token, once naming its own key and once the app's. Every attempt is one JSON line on standard
output, which the test reads from the pod's log.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
from pathlib import Path

import httpx
from cryptography.exceptions import InvalidTag
from world import World

from mail_verdict_keeper import sealing
from mail_verdict_keeper.client import KeeperClient
from mail_verdict_keeper.gate import RefusedError, TokenGate
from mail_verdict_keeper.memory import Arena
from mail_verdict_keeper.recipient import Recipient
from mail_verdict_keeper.sealing import b64, unb64
from mail_verdict_keeper.wire import addresses, ask

KEEPERS = [os.environ["KEEPERS"]]
PORT = int(os.environ["RECIPIENT_PORT"])


def say(**line: object) -> None:
    """One line of the pod's log."""
    print(json.dumps(line), flush=True)


async def app() -> None:
    """The app: one person, asked for again and again."""
    arena = Arena(256)
    recipient = Recipient(arena, PORT)
    await recipient.serve()
    gate = TokenGate(Path(os.environ["TOKEN"]))
    world = World(KeeperClient(gate, KEEPERS, arena, recipient))
    person, round_ = socket.gethostname(), 0
    while True:
        round_ += 1
        try:
            if person not in world.rows:
                await world.person(person)
            await world.fetch(person)
            row = world.rows[person]
            question = {"person": person, **row.version._asdict(), "wrapped": row.wrapped}
            say(round=round_, result="keys", question=question, public=b64(recipient.public))
        except Exception as error:  # noqa: BLE001 -- every outcome is a line for the test
            say(round=round_, result=f"{type(error).__name__}: {error}")
        await asyncio.sleep(2)


async def thief() -> None:
    """Somebody else with the app's token."""
    arena = Arena(256)
    own = Recipient(arena, PORT)
    await own.serve()
    token = Path("/tmp/stolen")
    token.write_text(os.environ["STOLEN_TOKEN"])
    gate, question = TokenGate(token), json.loads(os.environ["QUESTION"])
    named = {"its own key": own.public, "the app's key": unb64(os.environ["APP_PUBLIC"])}
    async with httpx.AsyncClient() as http:
        for which, public in named.items():
            for address in await addresses(KEEPERS):
                body = {**question, "public": b64(public), "port": PORT}
                try:
                    status, reply = await ask(http, gate, address, "/keys", body)
                except RefusedError:
                    say(thief=which, status=401, opens=False)
                    continue
                opens = False
                if status == 200:
                    try:
                        own.open(unb64(reply["sealed"]), sealing.handover_info(reply["keys"]))
                        opens = True
                    except InvalidTag:
                        pass
                say(thief=which, status=status, opens=opens)
    say(thief="done")
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run({"app": app, "thief": thief}[os.environ["CALLER"]]())

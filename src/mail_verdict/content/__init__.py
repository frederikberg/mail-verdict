"""
The format of a person's stored content, and how it is brought up to date.

A migration cannot rewrite sealed content: nobody's keys are there when it
runs. A release that changes what a sealed value holds adds a module here,
`v<number>_<what>.py`, with

    async def run(db: DatabaseConnection, scope: Scope) -> None

`users.content_version` is the number of the last step a person went through.
When their keys arrive, the steps above it run in order, in the web process,
with the person's scope open; their queued work, timers and journal readers
start only afterwards. Requests are answered meanwhile, so the code that reads
such content accepts both forms for as long as the step exists. A step runs
again from the start after a crash: it finds what is left to do by itself, in
short transactions, and names the account it writes for (`sealing_for`).
`upgrade.py` runs them.
"""

from __future__ import annotations

import pkgutil
import re

# The format before the first step.
_BASELINE = 1
_NAME = re.compile(r"v(\d+)_\w+")


def found_steps() -> dict[int, str]:
    """The module name of every step, by the version it leads to."""
    return {
        int(match[1]): module.name
        for module in pkgutil.iter_modules(__path__)
        if (match := _NAME.fullmatch(module.name))
    }


CURRENT_VERSION = max(found_steps(), default=_BASELINE)

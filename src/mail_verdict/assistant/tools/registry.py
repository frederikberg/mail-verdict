"""Every tool the assistant has, by name."""

from __future__ import annotations

from mail_verdict.assistant.tools import (
    accounts,
    calendar,
    contacts,
    mail,
    notes,
    orders,
    rules,
    setup,
)
from mail_verdict.assistant.tools.base import ToolSpec

_MODULES = (mail, accounts, calendar, contacts, orders, rules, notes, setup)


def all_tools() -> dict[str, ToolSpec]:
    """
    Every tool, by name.

    Raises:
        ValueError: Two tools share a name
    """
    tools: dict[str, ToolSpec] = {}
    for module in _MODULES:
        for spec in module.TOOLS:
            if spec.name in tools:
                raise ValueError(f"two assistant tools are named {spec.name!r}")
            tools[spec.name] = spec
    return tools

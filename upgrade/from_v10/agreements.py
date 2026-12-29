"""
Everybody's agreement to the AI providers version 10 already used for them.

The new version asks each person before their mail goes to a provider and
leaves that work out until they said yes (settings/agreements.py). Whoever is
moved had their mail prepared by these providers already, so the answer is
written for them, sealed with their keys like one of their own. They find it,
and can take it back, under Settings, Security, AI providers. An address that
comes into use later is asked about as always.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable
from typing import cast

from mail_verdict.seal.keys import unsealed
from mail_verdict.settings.agreements import (
    addresses_in_use,
    agreed_by,
    answer,
    providers_of,
)
from mail_verdict.settings.credentials import CREDENTIAL_ENV_VARS, ProviderCredentialRepository
from mail_verdict.settings.defaults import SETTING_DEFAULTS
from mail_verdict.settings.service import SettingsService
from upgrade.from_v10.people import People
from upgrade.from_v10.settings import New
from upgrade.from_v10.source import Source

Say = Callable[[str], None]


class NotAgreed(Exception):
    """The server's own question still finds an answer missing."""


async def agree(source: Source, people: People, new: New, say: Say) -> None:
    """
    Write what is missing, for everybody, and ask the server's own check
    whether it counts. Runs after the settings and the provider keys are there.

    Raises:
        NotAgreed: Somebody's work would wait for an answer after all
    """
    settings = SettingsService(people.db)
    await settings.load()
    stored = ProviderCredentialRepository(people.db, new.instance_key)
    written: dict[str, int] = {}
    for user_id in sorted(await people.with_keys()):
        with unsealed(people.ring(user_id)):
            missing = await _missing(people, settings, stored, user_id)
            if missing:
                await answer(people.db, user_id, dict.fromkeys(missing, True))
            agreed = await agreed_by(people.db, user_id)
        if waiting := [address for address in missing if address not in agreed]:
            raise NotAgreed(
                f"the agreement of person {user_id} to {', '.join(waiting)} does not count"
            )
        for address in missing:
            written[address] = written.get(address, 0) + 1
    for address, count in sorted(written.items()):
        say(f"provider_agreements: {address} for {count} people")
    for line in await without_a_key(source):
        say(line)


async def _missing(
    people: People, settings: SettingsService, stored: ProviderCredentialRepository,
    user_id: uuid.UUID,
) -> list[str]:
    """The addresses this person would be asked about."""
    return [
        use.address for use in await providers_of(people.db, settings.get, stored, user_id)
        if use.agreed is None
    ]


class _OldKeys:
    """Which provider keys there are: those the old database holds, and those
    this process finds where the server looks for its own."""

    def __init__(self, stored: set[str]) -> None:
        self._there = stored | {
            name for name, variable in CREDENTIAL_ENV_VARS.items() if os.environ.get(variable)
        }

    async def resolve_key(self, provider: str) -> str | None:
        return "there" if provider in self._there else None


async def _old_uses(source: Source) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """What the old settings send where: with a key at hand, and in all."""
    rows = {
        row["category"]: row["data"] for row in await source.all("SELECT * FROM settings")
    }

    def read(category: str) -> dict[str, object]:
        return {**SETTING_DEFAULTS[category], **rows.get(category, {})}

    stored = {
        row["provider"] for row in await source.all("SELECT provider FROM provider_credentials")
    }
    keys = cast(ProviderCredentialRepository, _OldKeys(stored))
    used, named = await addresses_in_use(read, keys), await addresses_in_use(read, None)
    return (
        {address: list(what) for address, what in used.items()},
        {address: list(what) for address, what in named.items()},
    )


async def in_use(source: Source) -> list[str]:
    """What the copy will agree to, for the plan."""
    used, _ = await _old_uses(source)
    return [
        f"provider_agreements: {address} ({', '.join(what)}) is agreed to for everybody it is "
        "used for" for address, what in sorted(used.items())
    ] + await without_a_key(source)


async def without_a_key(source: Source) -> list[str]:
    """
    Providers the settings name and no key was found for. Either they are not
    used, or the server gets their key from its environment.
    """
    used, named = await _old_uses(source)
    return [
        f"provider_agreements: {address} is set for {', '.join(what)}, but no key for it is "
        "stored, so nobody is agreed to it. If the server gets that key from its environment, "
        "give this tool the same variable" for address, what in sorted(named.items())
        if address not in used
    ]

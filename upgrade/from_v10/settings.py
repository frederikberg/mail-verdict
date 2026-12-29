"""
Where the two databases are, and the keys. Everything comes from the
environment, or from a file the environment names (`<NAME>_FILE`), never from
the command line, which every process on the machine can read.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

FROM_URL = "UPGRADE_FROM_URL"
FROM_POSTIMAP_KEY = "UPGRADE_FROM_POSTIMAP_KEY"
FROM_SERVER_KEY = "UPGRADE_FROM_SERVER_KEY"
TO_URL = "UPGRADE_TO_URL"
TO_OWNER_URL = "UPGRADE_TO_OWNER_URL"
TO_INSTANCE_KEY = "UPGRADE_TO_INSTANCE_KEY"

MEANING = {
    FROM_URL: "the old database, for a role that needs no more than to read it",
    FROM_POSTIMAP_KEY: "ENCRYPTION_KEY of the old PostIMAP (mailbox passwords)",
    FROM_SERVER_KEY: "ENCRYPTION_KEY of the old MailVerdict (provider keys, push)",
    TO_URL: "the new database, as the role the new MailVerdict connects with",
    TO_OWNER_URL: "the new database, as the role that owns PostIMAP's tables",
    TO_INSTANCE_KEY: "ENCRYPTION_KEY of the new MailVerdict",
}


class Missing(Exception):
    """A setting is not there. Names it and never a value."""


def read(name: str) -> str:
    """
    One setting, from `name` or from the file `<name>_FILE` names.

    Raises:
        Missing: Neither is set, or both are
    """
    value, file = os.environ.get(name), os.environ.get(f"{name}_FILE")
    if bool(value) == bool(file):
        raise Missing(f"set {name} or {name}_FILE: {MEANING[name]}")
    return value if value else Path(file).read_text().strip()  # type: ignore[arg-type]


def _plain(url: str) -> str:
    """A database address as asyncpg reads it."""
    return url.replace("postgresql+asyncpg://", "postgresql://", 1)


def _alchemy(url: str) -> str:
    """A database address as SQLAlchemy reads it."""
    return _plain(url).replace("postgresql://", "postgresql+asyncpg://", 1)


@dataclass(frozen=True)
class Old:
    """The installation that is left."""

    url: str
    postimap_key: str
    server_key: str

    @classmethod
    def from_environment(cls) -> Old:
        """Read it."""
        return cls(_plain(read(FROM_URL)), read(FROM_POSTIMAP_KEY), read(FROM_SERVER_KEY))

    def __repr__(self) -> str:
        return "Old(...)"


@dataclass(frozen=True)
class New:
    """The installation that is moved into."""

    url: str
    owner_url: str
    instance_key: str

    @classmethod
    def from_environment(cls) -> New:
        """Read it."""
        return cls(
            _alchemy(read(TO_URL)), _alchemy(read(TO_OWNER_URL)), read(TO_INSTANCE_KEY)
        )

    @property
    def dsn(self) -> str:
        """The app role's address as asyncpg reads it."""
        return _plain(self.url)

    def __repr__(self) -> str:
        return "New(...)"

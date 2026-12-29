"""
Which columns the database can read, and why.

Every column of every table this server owns is one of:

- sealed with a person's or an account's key (`types.Sealed`), or a keyed hash
  or digest of such a value (`BlindIndex`, `BlindSet`, `HashBytes`,
  `ContentDigest`): the type says so;
- encrypted with the instance key, for what belongs to nobody (`instance_key`);
- a key wrapped by its person's key (`wrapped`);
- readable, with the reason in words a person can be shown (`readable`).

A column that is none of them fails `unclassified`, which the test suite runs.
`docs/classification.json` is the exported list; the Security page tells a
person what the operator can see from it. PostIMAP's tables are classified in
its own repository, and `postimap/classification.json` is this server's copy.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import Column, MetaData
from sqlalchemy.orm import DeclarativeBase

from mail_verdict.seal.types import BlindIndex, BlindSet, ContentDigest, HashBytes, Sealed


def readable(reason: str) -> dict[str, str]:
    """`info` of a column stored as it is, with why it has to be."""
    return {"readable": reason}


def instance_key(what: str) -> dict[str, str]:
    """`info` of a column encrypted with the instance key."""
    return {"instance": what}


def wrapped(reason: str) -> dict[str, str]:
    """`info` of a column holding a key encrypted with its person's key."""
    return {"wrapped": reason}


def classify(column: Column[Any]) -> dict[str, Any] | None:
    """One column's entry, or None when the model does not say what it is."""
    kind = column.type
    if isinstance(kind, Sealed):
        return {"form": "sealed", "key": kind.keyed_by, "domain": kind.domain, "holds": kind.holds}
    if isinstance(kind, ContentDigest):
        return {"form": "digest", "key": kind.keyed_by, "domain": kind.domain}
    if isinstance(kind, BlindSet):
        return {"form": "hash", "key": kind.keyed_by, "domain": kind.domain, "array": True}
    if isinstance(kind, (BlindIndex, HashBytes)):
        return {"form": "hash", "key": kind.keyed_by, "domain": kind.domain}
    if column.info.get("instance"):
        return {"form": "sealed", "key": "instance", "what": column.info["instance"]}
    if column.info.get("wrapped"):
        return {"form": "wrapped", "reason": column.info["wrapped"]}
    if column.info.get("readable"):
        return {"form": "readable", "reason": column.info["readable"]}
    return None


def owned_tables(base: type[DeclarativeBase], postimap: dict[str, Any]) -> dict[str, str]:
    """The tables this server owns, each with what it holds: the first
    paragraph of its model's docstring.

    Args:
        base: The declarative base the models hang off
        postimap: PostIMAP's classification, whose tables are left out
    """
    theirs = set(postimap["tables"]) | set(postimap["unclassified_tables"])
    return {
        model.__tablename__: " ".join((model.__doc__ or "").split("\n\n")[0].split())
        for model in (mapper.class_ for mapper in base.registry.mappers)
        if model.__tablename__ not in theirs
    }


def classification(metadata: MetaData, tables: dict[str, str]) -> dict[str, Any]:
    """The list of every column of the named tables.

    Args:
        metadata: The models
        tables: Table name -> what the table holds, in plain words

    Raises:
        ValueError: A column is not classified
    """
    missing = unclassified(metadata, tables)
    if missing:
        raise ValueError("not classified: " + ", ".join(missing))
    return {
        "service": "mail-verdict",
        "tables": {
            name: {
                "holds": holds,
                "columns": {c.name: classify(c) for c in metadata.tables[name].columns},
            }
            for name, holds in sorted(tables.items())
        },
    }


def unclassified(metadata: MetaData, tables: dict[str, str]) -> list[str]:
    """Every column of the named tables that says neither that it is sealed
    nor why it is readable."""
    return [
        f"{name}.{column.name}"
        for name in sorted(tables)
        for column in metadata.tables[name].columns
        if classify(column) is None
    ]

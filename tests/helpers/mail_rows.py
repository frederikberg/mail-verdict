"""Insert and read single rows of the mirrored mail tables in pg tests.

The messages, attachments, glacier_messages and glacier_attachments tables
are seeded through these two helpers so that how their columns are written
lives in one place: a pg test that needs a mail row calls here rather than
spelling its own INSERT, and a schema change that restricts those columns
touches this module instead of every test.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from mail_verdict.database.models import Base


async def insert_row(session: AsyncSession, model: type[Base], **values: Any) -> None:
    """Insert one row of `model` on `session`; keyword names are column names.

    Values go in as Python values: lists and dicts for JSON columns,
    datetimes with a time zone, bytes for bytea. A column not named is
    left to the database default, except where the model carries a
    Python-side default of its own.
    """
    await session.execute(insert(model.__table__).values(**values))


async def read_row(
    session: AsyncSession, model: type[Base], row_id: Any, *columns: str
) -> Any:
    """Select `columns` of the one row of `model` whose id is `row_id`.

    Returns the result Row: read a column by attribute (`row.subject`),
    by position, or through `row._mapping["subject"]`. Raises when the id
    matches no row or more than one.
    """
    table = model.__table__
    result = await session.execute(
        select(*(table.c[name] for name in columns)).where(table.c.id == row_id),
    )
    return result.one()

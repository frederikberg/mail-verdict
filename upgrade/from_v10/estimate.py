"""
How long a copy takes, from the size of what is moved.
"""

from __future__ import annotations

from upgrade.from_v10.plan import TABLES
from upgrade.from_v10.source import Source

# Measured on an invented mailbox of 14,000 mails with 4 GB of content, on six
# shared cores with both databases on the same machine: what is read, sealed
# and written per second.
MEGABYTES_PER_SECOND = 20.0
ROWS_PER_SECOND = 3000.0
STARTUP_SECONDS = 20.0


async def estimate(source: Source) -> str:
    """One sentence: about how long, and from what."""
    moved = [table.name for table in TABLES if table.how == "moved"]
    megabytes = await source.value(
        "SELECT coalesce(sum(pg_total_relation_size(c.oid)), 0) / 1000000.0 FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relkind = 'r' AND c.relname = ANY($1::text[])", moved,
    )
    rows = 0
    for name in moved:
        rows += await source.value(f'SELECT count(*) FROM "{name}"')
    seconds = (
        STARTUP_SECONDS + float(megabytes) / MEGABYTES_PER_SECOND + rows / ROWS_PER_SECOND
    )
    return (
        f"to move: {rows} rows, {float(megabytes):.0f} MB. About {seconds / 60:.0f} minutes for "
        "the copy and as long again for the check, on a machine like the one this was "
        "measured on (estimate.py)"
    )

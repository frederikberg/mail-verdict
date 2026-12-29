"""
The database role a deployment gives this server.

It owns its own tables and reads and writes PostIMAP's only as far as
`postimap_app` allows. The container's own user is a superuser, which is what
PostIMAP and a test's seeding use, and no write of that user shows whether
PostgreSQL would let the server do the same.
"""

from __future__ import annotations

from sqlalchemy import make_url, text
from sqlalchemy.ext.asyncio import create_async_engine

APP_ROLE = "mailverdict"
_PASSWORD = "app-role-test"  # noqa: S105 -- throwaway, container-local only

# The roles are cluster-wide, the right to make tables is per database.
_SETUP = (
    "DO $$ BEGIN CREATE ROLE postimap_app NOLOGIN; "
    "EXCEPTION WHEN duplicate_object OR unique_violation THEN NULL; END $$",
    f"DO $$ BEGIN CREATE ROLE {APP_ROLE} LOGIN PASSWORD '{_PASSWORD}' IN ROLE postimap_app; "
    "EXCEPTION WHEN duplicate_object OR unique_violation THEN NULL; END $$",
    f"GRANT CREATE ON SCHEMA public TO {APP_ROLE}",
)


def as_the_app(database_url: str) -> str:
    """The same database, signed in to as this server is in a deployment."""
    url = make_url(database_url).set(username=APP_ROLE, password=_PASSWORD)
    return url.render_as_string(hide_password=False)


async def create_app_role(database_url: str) -> None:
    """Make the role, as a deployment does before either service starts."""
    engine = create_async_engine(database_url)
    try:
        async with engine.begin() as connection:
            for statement in _SETUP:
                await connection.execute(text(statement))
    finally:
        await engine.dispose()

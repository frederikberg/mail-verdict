"""
What an agent is told over MCP by a server whose person is or was locked: the
shipped server as a process of its own, the keeper as its image, and one test
per kind of key an agent can come with.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from sqlalchemy import update

from mail_verdict.api.locked import LockedMiddleware
from mail_verdict.auth.principal import OWNER_USER_ID, Principal
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import Account, SyncState
from mail_verdict.postimap.catching_up import _lagging_since
from mail_verdict.seal.errors import PersonLocked
from tests.helpers.auth import as_principal
from tests.helpers.devices import Agent, Phone
from tests.helpers.enrolment import key_service, mailbox
from tests.helpers.mail_rows import insert_row
from tests.helpers.mcp_http import McpHttpSession
from tests.pg.test_unlock_people_pg import (
    _access_key,
    _everything_restarts,
    database_url,
    db,
    server,
    somebody,
)
from tests.setup.auth import TestIssuer
from tests.setup.keeper import RunningKeeper
from tests.setup.server_process import ServerProcess

__all__ = ["database_url", "db", "server", "somebody"]
pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(240)]


async def _agent(
    phone: Phone, db: DatabaseConnection, issuer: TestIssuer,  # noqa: F811
    scopes: list[str] | None = None,
) -> Agent:
    """An agent of the phone's person, with an agent key for its access key."""
    assert phone.user_id is not None
    subject, sign_in = await _access_key(db, issuer, phone.user_id, scopes=scopes)
    made = await phone.call(
        "POST", "/api/unlock/agent-keys", {"subject": subject, **await phone.proof()},
    )
    assert made.status_code == 200, made.text
    return Agent(phone.url, sign_in, made.json()["agent_key"])


async def _over_mcp(agent: Agent, name: str) -> tuple[list[str], dict[str, Any]]:
    """What a fresh MCP session of the agent shows as tools, and the result of
    calling one."""
    headers = {"Authorization": f"Bearer {agent.token}", "X-Agent-Key": agent.agent_key or ""}

    def talk() -> tuple[list[str], dict[str, Any]]:
        with httpx.Client(base_url=agent.url, timeout=60) as client:
            session = McpHttpSession(client, "/mcp/", headers)
            tools = [t["name"] for t in session.list_tools(headers)["result"]["tools"]]
            return tools, session.call_tool(name, {}, headers)["result"]

    return await asyncio.to_thread(talk)


async def test_a_full_key_unlocks_on_its_own_call_and_hears_since_when_mail_is_behind(
    server: ServerProcess, keeper: RunningKeeper, somebody: str,  # noqa: F811
    db: DatabaseConnection, database_url: str, auth_issuer: TestIssuer,  # noqa: F811
) -> None:
    phone = Phone(server.url, somebody)
    assert (await phone.set_up()).status_code == 200
    agent = await _agent(phone, db, auth_issuer)
    last_pass = datetime.now(UTC) - timedelta(hours=3)
    async with key_service(db, database_url, keeper) as (service, held):
        account_id, _ = await mailbox(db, service, held, uuid.UUID(phone.user_id))
        async with db.session() as session:
            await session.execute(
                update(Account).where(Account.id == account_id)
                .values(is_active=True, state="active")
            )
            await insert_row(
                session, SyncState, account_id=account_id, last_incr_sync=last_pass,
            )

    _, before = await _over_mcp(agent, "list_accounts")
    assert before["structuredContent"]["result"][0]["name"] == "box"
    assert "catching_up_since" not in json.dumps(before)

    _everything_restarts(server, keeper)
    _, woke = await _over_mcp(agent, "list_accounts")
    assert not woke.get("isError"), woke
    assert woke["structuredContent"]["result"][0]["name"] == "box"
    assert datetime.fromisoformat(woke["structuredContent"]["catching_up_since"]) == last_pass
    # A model that is shown the text alone reads it too.
    assert "catching_up_since" in woke["content"][-1]["text"]

    async with db.session() as session:
        await session.execute(
            update(SyncState).where(SyncState.account_id == account_id)
            .values(last_incr_sync=datetime.now(UTC))
        )
    _, after = await _over_mcp(agent, "list_accounts")
    assert "catching_up_since" not in json.dumps(after)


async def test_a_calendar_key_is_told_it_is_paused_while_its_person_is_locked(
    server: ServerProcess, keeper: RunningKeeper, somebody: str,  # noqa: F811
    db: DatabaseConnection, auth_issuer: TestIssuer,  # noqa: F811
) -> None:
    phone = Phone(server.url, somebody)
    assert (await phone.set_up()).status_code == 200
    agent = await _agent(phone, db, auth_issuer, ["calendar:read"])
    tools, answered = await _over_mcp(agent, "list_calendars")
    assert not answered.get("isError"), answered

    _everything_restarts(server, keeper)
    while_locked, paused = await _over_mcp(agent, "list_calendars")
    assert while_locked == tools, "it connects and sees its tools as ever"
    assert paused["isError"]
    told = json.loads(paused["content"][0]["text"])
    assert told["detail"] == "locked" and told["message"].startswith("Paused")
    assert datetime.fromisoformat(told["locked_since"]) <= datetime.now(UTC)
    _, beyond = await _over_mcp(agent, "list_accounts")
    assert "scope_required" in beyond["content"][0]["text"], "its grant holds it all the same"

    assert (await phone.unlock()).status_code == 200
    async with asyncio.timeout(40):
        while (await _over_mcp(agent, "list_calendars"))[1].get("isError"):
            await asyncio.sleep(0.2)


async def test_an_access_key_without_its_agent_key_reaches_no_tool(
    server: ServerProcess, somebody: str, db: DatabaseConnection,  # noqa: F811
    auth_issuer: TestIssuer,
) -> None:
    phone = Phone(server.url, somebody)
    assert (await phone.set_up()).status_code == 200
    assert phone.user_id is not None
    _, sign_in = await _access_key(db, auth_issuer, phone.user_id)
    refused = await Agent(server.url, sign_in).call("POST", "/mcp/", {})
    assert (refused.status_code, refused.json()) == (403, {"detail": "device_required"})


async def test_a_change_cut_short_by_a_lock_is_not_reported_as_undone(
    migrated_db: DatabaseConnection,
) -> None:
    """ "Try again later" would make an agent send its mail twice."""
    tools = FastMCP(name="two tools")
    tools.add_middleware(LockedMiddleware(tools))

    @tools.tool(annotations={"readOnlyHint": True})
    async def look() -> str:
        raise PersonLocked("locked in the middle")

    @tools.tool(annotations={"readOnlyHint": False})
    async def send() -> str:
        raise PersonLocked("locked in the middle")

    with as_principal(Principal(user_id=OWNER_USER_ID, subject="s", is_admin=False)):
        async with Client(tools) as client:
            with pytest.raises(ToolError, match="nothing was done"):
                await client.call_tool("look", {})
            with pytest.raises(ToolError, match="not known") as cut_short:
                await client.call_tool("send", {})
    assert "Try again" not in str(cut_short.value)


_LOST, _BACK = datetime(2026, 3, 1, 3, tzinfo=UTC), datetime(2026, 3, 1, 8, tzinfo=UTC)


@pytest.mark.parametrize(("state", "last_pass", "last_folder", "since"), [
    # In the middle of the pass: a folder that is done says nothing about the others.
    ("syncing", _LOST - timedelta(minutes=5), _BACK + timedelta(minutes=1),
     _LOST - timedelta(minutes=5)),
    # The sync service has not noticed anything yet.
    ("active", _LOST + timedelta(minutes=5), None, _LOST),
    ("active", _LOST, _BACK + timedelta(minutes=2), None),
    # A connection that broke weeks later has nothing to do with that night.
    ("syncing", _BACK + timedelta(days=20), None, _BACK + timedelta(days=20)),
    ("syncing", None, None, None),
])
async def test_since_when_an_account_is_behind(
    state: str, last_pass: datetime | None, last_folder: datetime | None,
    since: datetime | None,
) -> None:
    assert _lagging_since(state, last_pass, last_folder, (_BACK, _LOST)) == since

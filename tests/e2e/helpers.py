"""
Polling helpers for the e2e layer.

Syncs are asynchronous (an account takes roughly ten seconds to reach
`active`; a non-INBOX folder's first backfill can lag behind that). A
fixed sleep-then-check is how a suite like this goes flaky and then gets
ignored -- every wait here polls a real condition with a bounded timeout
and fails with a message naming exactly what never happened.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

import httpx

from tests.setup.waiting import wait_for

T = TypeVar("T")

# The one push relay the server under test allows; nothing answers there.
PUSH_RELAY = "https://push.invalid"

TEST_DOMAIN = "e2e.test.local"


def unique_email(prefix: str) -> str:
    """A unique mailbox address for one test -- Dovecot creates it on first login."""
    return f"{prefix}-{uuid.uuid4().hex[:8]}@{TEST_DOMAIN}"


async def wait_for_async(
    check: Callable[[], Awaitable[T | None]],
    *,
    timeout_s: float = 30.0,
    interval_s: float = 0.2,
    description: str,
) -> T:
    """The `await`-aware twin of wait_for, for a check that itself needs a DB session.

    `wait_for` calling an `async def check` would just collect never-awaited
    coroutine objects (always truthy) and return on the first iteration
    without checking anything -- this is the version that actually awaits.
    """
    deadline = time.monotonic() + timeout_s
    last_result: T | None = None
    while time.monotonic() < deadline:
        last_result = await check()
        if last_result:
            return last_result
        await asyncio.sleep(interval_s)
    raise TimeoutError(
        f"{description} did not happen within {timeout_s}s (last observed: {last_result!r})"
    )


def wait_for_account_active(
    client: httpx.Client, account_id: str, timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Poll an account until PostIMAP reports it `active`.

    `error` is not terminal -- PostIMAP retries with backoff and recovers on
    its own once the cause clears -- so a first attempt that loses its
    connection under load is not a failure of anything this asserts. Only
    `disabled` means PostIMAP has stopped trying. A genuinely wrong host or
    password therefore costs the full timeout rather than failing at once,
    and the message carries the last error PostIMAP reported.
    """
    deadline = time.monotonic() + timeout_s
    last_state = "unknown"
    last_error: str | None = None
    while time.monotonic() < deadline:
        resp = client.get(f"/api/accounts/{account_id}")
        assert resp.status_code == 200, resp.text
        account = resp.json()
        last_state = account["state"]
        if last_state == "active":
            return account
        if last_state == "disabled":
            raise AssertionError(f"Account was disabled: {account['state_error']}")
        last_error = account["state_error"]
        time.sleep(0.2)
    raise TimeoutError(
        f"Account {account_id} did not reach 'active' within {timeout_s}s "
        f"(last state: {last_state!r}, last error: {last_error!r})"
    )


def wait_for_folder(
    client: httpx.Client, account_id: str, imap_name: str, timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Poll an account's folder list until one with the given imap_name appears."""
    def _check() -> dict[str, Any] | None:
        resp = client.get(f"/api/accounts/{account_id}/folders")
        assert resp.status_code == 200, resp.text
        for folder in resp.json():
            if folder["imap_name"] == imap_name:
                return folder
        return None

    return wait_for(_check, timeout_s=timeout_s, description=f"Folder {imap_name!r} discovered")


def wait_for_folder_synced(
    client: httpx.Client, account_id: str, imap_name: str, timeout_s: float = 90.0,
) -> dict[str, Any]:
    """Poll until a folder has finished its first sync (initial_sync_done).

    Deleting a folder is refused while this is false -- see
    folder_management.py's own backfill guard -- so anything that deletes
    a freshly created folder in a test needs this rather than
    wait_for_folder(), which only waits for the folder to be discovered.
    PostIMAP backfills one folder per account at a time, so this can sit
    a while behind whatever else the account is already syncing --
    generous by default rather than tuned to the fastest observed case.
    """
    def _check() -> dict[str, Any] | None:
        resp = client.get(f"/api/accounts/{account_id}/folders")
        assert resp.status_code == 200, resp.text
        for folder in resp.json():
            if folder["imap_name"] == imap_name and folder["initial_sync_done"]:
                return folder
        return None

    return wait_for(
        _check, timeout_s=timeout_s, description=f"Folder {imap_name!r} finished its first sync",
    )


def wait_for_dav_account_active(
    client: httpx.Client, dav_account_id: str, timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Poll a DAV account until PostIMAP reports it `active` -- the CalDAV/CardDAV
    counterpart of wait_for_account_active.

    `error` is not terminal: PostIMAP retries an account that failed to connect,
    with backoff, and recovers on its own once the cause clears. A first attempt
    that loses a connection under load therefore lands in `error` and then goes
    `active` a second later, so treating the first sighting as fatal fails a test
    for something the system handles. Only `disabled` means PostIMAP has stopped
    trying; anything else runs the clock out and reports the last error it saw."""
    deadline = time.monotonic() + timeout_s
    last_state = "unknown"
    last_error: str | None = None
    while time.monotonic() < deadline:
        resp = client.get(f"/api/dav-accounts/{dav_account_id}")
        assert resp.status_code == 200, resp.text
        account = resp.json()
        last_state = account["state"]
        if last_state == "active":
            return account
        if last_state == "disabled":
            raise AssertionError(f"DAV account was disabled: {account['state_error']}")
        last_error = account["state_error"]
        time.sleep(0.2)
    raise TimeoutError(
        f"DAV account {dav_account_id} did not reach 'active' within {timeout_s}s "
        f"(last state: {last_state!r}, last error: {last_error!r})"
    )


def wait_for_dav_collection(
    client: httpx.Client, dav_account_id: str, display_name: str, timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Poll a DAV account's collections until one with the given display_name appears --
    proves PostIMAP's own backfill discovered a calendar or address book that was
    created directly on the server, before the account existed."""
    def _check() -> dict[str, Any] | None:
        resp = client.get(f"/api/dav-accounts/{dav_account_id}")
        assert resp.status_code == 200, resp.text
        for collection in resp.json()["collections"]:
            if collection["display_name"] == display_name:
                return collection
        return None

    return wait_for(
        _check, timeout_s=timeout_s, description=f"Collection {display_name!r} discovered",
    )


def wait_for_event_synced(
    client: httpx.Client, object_id: str, timeout_s: float = 20.0,
) -> dict[str, Any]:
    """Poll one calendar event until `pending` clears -- `etag` set means the create
    or edit actually reached the real server, not just this row."""
    def _check() -> dict[str, Any] | None:
        resp = client.get(f"/api/calendar/events/{object_id}")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        return None if body["pending"] else body

    return wait_for(_check, timeout_s=timeout_s, description=f"Event {object_id} synced")


def wait_for_mailpit_message(
    base_url: str, subject: str, timeout_s: float = 20.0,
) -> dict[str, Any]:
    """Poll Mailpit's HTTP API until a message with the given subject shows up.

    Proves PostIMAP actually transmitted the outbox row over SMTP -- a
    real delivery to a real (if throwaway) SMTP sink, not a mock.
    """
    def _check() -> dict[str, Any] | None:
        resp = httpx.get(f"{base_url}/api/v1/messages", timeout=5.0)
        assert resp.status_code == 200, resp.text
        for summary in resp.json()["messages"]:
            if summary["Subject"] == subject:
                return summary
        return None

    return wait_for(_check, timeout_s=timeout_s, description=f"Mailpit received {subject!r}")

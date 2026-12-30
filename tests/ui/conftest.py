"""
UI-layer fixtures: a real browser (Playwright, via pytest-playwright) on the
shared stack of tests/setup/stack.py, the one the e2e layer runs on.

`app_server` is the server's address. A page opened there acts as the instance
owner, on a device that is set up and unlocked: the browser cannot add a header
to every request it makes, its event stream included, so the server adds both
proofs to a request that brings no token (tests/setup/served_as.py). A page
that is to go through set-up or be let in brings a token of its own:
`browser.new_context(extra_http_headers=bearer(...))`.

`api_client` acts as the same person, for seeding and for asserting state the
browser never shows. Content in the database opens inside
`with stack.owner.unsealed():`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Page, Request, Response

from tests.setup.auth import OWNER_SUBJECT, TestIssuer
from tests.setup.stack import Person, Stack, running_stack
from tests.setup.stack_fixtures import (  # noqa: F401 -- fixtures and a hook of this layer
    db,
    dovecot_container,
    mailpit_container,
    owner_keys,
    postgres_container,
    postimap_container,
    pytest_runtest_makereport,
    radicale_container,
    reports_of,
)

_REPO_ROOT = Path(__file__).parent.parent.parent
_TOKEN_LIFETIME_S = 24 * 3600


def _assert_ui_build_is_fresh() -> None:
    """
    Fail loudly, naming the build command, rather than skip.

    A stale build is worse than a missing one -- the suite would pass
    against markup a source change never reached, silently. This project
    does not skip a test layer for a missing capability; a missing or
    outdated ui/build is exactly that kind of capability.
    """
    build_index = _REPO_ROOT / "ui" / "build" / "index.html"
    if not build_index.exists():
        raise RuntimeError(
            "tests/ui/ serves ui/build directly and it does not exist. Build it first:\n\n"
            "    cd ui && npm run build\n"
        )

    build_mtime = build_index.stat().st_mtime
    src_dir = _REPO_ROOT / "ui" / "src"
    stale = [p for p in src_dir.rglob("*") if p.is_file() and p.stat().st_mtime > build_mtime]
    if stale:
        newest = max(stale, key=lambda p: p.stat().st_mtime)
        raise RuntimeError(
            f"ui/build is older than {newest.relative_to(_REPO_ROOT)} -- rebuild it:\n\n"
            "    cd ui && npm run build\n"
        )


@pytest.fixture(scope="session", autouse=True)
def _ui_build_fresh() -> None:
    """Every test in this directory depends on this implicitly, via autouse."""
    _assert_ui_build_is_fresh()


def _print_failed_request(request: Request) -> None:
    """A request without an answer; one the page itself gave up is ordinary."""
    if request.failure != "net::ERR_ABORTED":
        print(f"no answer: {request.method} {request.url}: {request.failure}")


def _print_refused_request(response: Response) -> None:
    if response.status >= 400:
        print(f"answered {response.status}: {response.request.method} {response.url}")


@pytest.fixture(autouse=True)
def _failed_requests_are_told(request: pytest.FixtureRequest) -> None:
    """A failed test shows which of its page's requests went wrong, and how."""
    if "page" in request.fixturenames:
        page: Page = request.getfixturevalue("page")
        page.on("requestfailed", _print_failed_request)
        page.on("response", _print_refused_request)


def _prove_mail_key(person: Person) -> None:
    """Give somebody a second way in, as everybody has who is past their first
    days: with one alone, every page carries a card that says so."""
    async def prove() -> None:
        phone = person.phone
        made = await phone.call("POST", "/api/unlock/mail-key", await phone.proof())
        proven = await phone.call(
            "POST", "/api/unlock/mail-key/prove", {"mail_key": made.json()["mail_key"]},
        )
        assert proven.status_code == 200, proven.text

    with ThreadPoolExecutor(1) as pool:
        pool.submit(asyncio.run, prove()).result()


@pytest.fixture(scope="session")
def stack(
    _container_runtime: None, auth_issuer: TestIssuer, tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[Stack]:
    """Every service, running, and the owner set up."""
    with running_stack(
        tmp_path_factory.mktemp("stack"), auth_issuer,
        acting_as=auth_issuer.mint(OWNER_SUBJECT, expires_in=_TOKEN_LIFETIME_S),
    ) as running, reports_of(running):
        running.serve_device_of(running.owner)
        _prove_mail_key(running.owner)
        yield running


@pytest.fixture(scope="session")
def app_server(stack: Stack) -> str:
    """Where the application answers."""
    return stack.server.url


@pytest.fixture(scope="session")
def api_client(stack: Stack) -> httpx.Client:
    """Requests as the person every page acts as."""
    return stack.owner.client

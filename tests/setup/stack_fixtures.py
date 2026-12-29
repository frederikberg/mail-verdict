"""
What every layer on the shared stack has besides the stack itself: the stack's
containers under the names tests/setup/containers.py gives them, a database
connection, the owner's keys, and the services' report under a failed test.
A layer's conftest imports these by name, defines `stack`, and calls
`reports_of` around it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Generator, Iterator
from contextlib import contextmanager

import pytest
import pytest_asyncio
from testcontainers.community.postgres import PostgresContainer
from testcontainers.core.container import DockerContainer

from mail_verdict.config.loader import DatabaseConfig
from mail_verdict.database.connection import DatabaseConnection
from tests.setup.stack import SAYS, Stack

_RUNNING: list[Stack] = []
_SEEN: set[str] = set()


@contextmanager
def reports_of(stack: Stack) -> Iterator[Stack]:
    """Have failed tests carry what this stack's services say."""
    _RUNNING.append(stack)
    try:
        yield stack
    finally:
        _RUNNING.clear()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None],
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Add what the services say to a failed test, once per failure: a fixture
    that failed fails every test that wants it, and a wait in vain has said it."""
    report = yield
    if report.failed and _RUNNING and call.excinfo is not None:
        reason = str(call.excinfo.value)
        if reason not in _SEEN and SAYS not in reason:
            _SEEN.add(reason)
            report.sections.append(("services", _RUNNING[0].report()))
    return report


# The container fixtures of tests/setup/containers.py, answered by the stack, so
# that the endpoints derived from them are the stack's too.
@pytest.fixture(scope="session")
def postgres_container(stack: Stack) -> PostgresContainer:
    """The stack's database."""
    return stack.postgres


@pytest.fixture(scope="session")
def postimap_container(stack: Stack) -> DockerContainer:
    """The stack's PostIMAP."""
    return stack.postimap


@pytest.fixture(scope="session")
def dovecot_container(stack: Stack) -> DockerContainer:
    """The stack's mail server."""
    return stack.dovecot


@pytest.fixture(scope="session")
def mailpit_container(stack: Stack) -> DockerContainer:
    """Where the stack's sent mail ends up."""
    return stack.mailpit


@pytest.fixture(scope="session")
def radicale_container(stack: Stack) -> DockerContainer:
    """The stack's calendar and contacts server."""
    return stack.radicale


@pytest_asyncio.fixture()
async def db(postgres_url: str) -> AsyncIterator[DatabaseConnection]:
    """A database connection of the test's own, for assertions and seeding.
    Content opens inside `with stack.owner.unsealed():`."""
    connection = DatabaseConnection(
        DatabaseConfig(url=postgres_url, pool_size=2, max_overflow=0, reserved_for_requests=0)
    )
    await connection.init()
    try:
        yield connection
    finally:
        await connection.close()


@pytest.fixture()
def owner_keys(stack: Stack) -> Iterator[None]:
    """Opens the owner's content for a test that reads or writes the database
    itself: every account they have when the test starts. For one made later,
    or somebody else, `with stack.person(...).unsealed():`."""
    with stack.owner.unsealed():
        yield

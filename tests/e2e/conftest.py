"""
e2e-layer fixtures: the shipped server as a process of its own, PostIMAP and
the keeper, against a real database, mail server and calendar server
(tests/setup/stack.py), started once per session.

`app_client` acts as the instance owner, who has keys and is unlocked. Anybody
else is one line: `stack.person("ada")`. A failed test carries what each
service reports.
"""

from __future__ import annotations

from collections.abc import Iterator

import httpx
import pytest

from tests.e2e.helpers import PUSH_RELAY
from tests.setup.auth import TestIssuer
from tests.setup.stack import Stack, running_stack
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


@pytest.fixture(scope="session")
def stack(
    _container_runtime: None, auth_issuer: TestIssuer, tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[Stack]:
    """Every service, running."""
    with running_stack(
        tmp_path_factory.mktemp("stack"), auth_issuer,
        environment={"MAIL_VERDICT_PUSH_RELAY_URLS": PUSH_RELAY},
    ) as running, reports_of(running):
        yield running


@pytest.fixture(scope="session")
def app_client(stack: Stack) -> httpx.Client:
    """Requests as the instance owner, unlocked. A test acting as someone
    else passes its own Authorization header, or takes `stack.person(...)`."""
    return stack.owner.client

"""Fixtures shared by the keeper's tests."""

from __future__ import annotations

import gc
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import httpx
import pytest
from world import Copies, World, make_secrets

from mail_verdict_keeper.gate import SharedSecretGate
from mail_verdict_keeper.keeper import Keeper
from mail_verdict_keeper.server import Application


@pytest.fixture(autouse=True)
def secret_memory_given_back() -> Iterator[None]:
    """Free the secret regions of a test's keepers: they count against one limit per user."""
    yield
    gc.collect()


@pytest.fixture
def secrets_folder(tmp_path: Path) -> Path:
    """Role secrets for one test."""
    return make_secrets(tmp_path / "secrets")


@pytest.fixture
async def keeper(secrets_folder: Path) -> Keeper:
    """A single copy inside the test's own process."""
    return Keeper(SharedSecretGate(secrets_folder, "keeper"), [], 1, 0, 5.0)


def inside(keeper: Keeper, secrets_folder: Path, role: str = "app") -> World:
    """A caller wired straight to a copy in this process, without a socket."""
    world = World.with_secrets(secrets_folder, ["127.0.0.1:1"], role)
    transport = httpx.ASGITransport(app=Application(keeper), client=("127.0.0.1", 1))
    world.client.http = httpx.AsyncClient(transport=transport)
    return world


@pytest.fixture
async def world(keeper: Keeper, secrets_folder: Path) -> AsyncIterator[World]:
    """The app, talking to the single copy of this process."""
    yield inside(keeper, secrets_folder)


@pytest.fixture
def copies(tmp_path: Path) -> Iterator[Copies]:
    """Three keeper processes' worth of configuration; the test starts them."""
    group = Copies(tmp_path, [55621, 55622, 55623])
    yield group
    group.stop()

"""
How an area plugs its background work in.

A package of this server that does something without being asked has a module
`background.py`:

    def register(background: Background) -> None:
        background.person_timer("retention", _LOCK_KEY, sweep, every_seconds=3600)
        background.journal("alerts", raise_alerts, types=["message"])
        register_orders(background)          # queues: background.queue(...)

`load_areas` finds every such module, so nothing is listed anywhere. It is
called in each process of the server (`processes/`) and each registration
names the process it runs in; in the others it does nothing. The processes
beside the web process are search's alone and load only that area: the others
would keep them from answering for several seconds of a CPU.
"""

from __future__ import annotations

import importlib
import importlib.util
import logging
import pkgutil
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol

import mail_verdict
from mail_verdict.auth.scope import Scope
from mail_verdict.background.journal import CatchUp, Handle, JournalReaders
from mail_verdict.background.people import PersonJob, PersonTimer
from mail_verdict.postimap.listener import (
    EventHandler,
    PostimapEvent,
    PostimapListener,
    ReconnectHandler,
    parse_dsn_from_sqlalchemy_url,
)
from mail_verdict.queue.notify import ReconciliationTimer

if TYPE_CHECKING:
    from sqlalchemy import Table

    from mail_verdict.api.event_ring import EventRing
    from mail_verdict.config import InfraConfig
    from mail_verdict.database.connection import DatabaseConnection
    from mail_verdict.push.vapid import VapidKeyRepository
    from mail_verdict.queue.manager import QueueManager
    from mail_verdict.queue.notify import WorkQueueNotifier
    from mail_verdict.queue.supervisor import WorkerBody
    from mail_verdict.queue.work_queue import WorkQueue
    from mail_verdict.settings.credentials import ProviderCredentialRepository
    from mail_verdict.settings.secret_store import SecretRepository
    from mail_verdict.settings.service import SettingsService

logger = logging.getLogger(__name__)

Process = Literal["web", "search", "writer"]
SearchOperation = Callable[[Scope, dict[str, Any]], Awaitable[Any]]

# The area whose work the search processes and the writer do.
_BESIDE_THE_WEB_PROCESS = "search"

# One lock per process that reads the journal; only `web` and `writer` do.
_WEB_JOURNAL_LOCK_KEY = 761_036_700
_WRITER_JOURNAL_LOCK_KEY = 761_036_800


@dataclass(frozen=True)
class Services:
    """What background work is given. Every process has all of it but the live
    updates (`event_ring`), which reach clients from the web process alone."""

    config: InfraConfig
    db: DatabaseConnection
    settings: SettingsService
    credentials: ProviderCredentialRepository
    secrets: SecretRepository
    vapid: VapidKeyRepository
    queues: QueueManager
    notifier: WorkQueueNotifier
    event_ring: EventRing | None


class Service(Protocol):
    """Anything with a life of its own."""

    async def start(self) -> None:
        """Begin."""

    async def stop(self) -> None:
        """End, leaving nothing running."""


class Background:
    """What one process runs."""

    def __init__(self, services: Services, process: Process) -> None:
        self.services, self.process = services, process
        self.search_operations: dict[str, SearchOperation] = {}
        self.journal_readers = JournalReaders(
            services.db,
            _WRITER_JOURNAL_LOCK_KEY if process == "writer" else _WEB_JOURNAL_LOCK_KEY,
        )
        self.change_handlers: list[EventHandler] = [self._nudge_readers]
        self.reconnect_handlers: list[ReconnectHandler] = []
        self._services: list[Service] = []
        self._started: list[Service] = []

    def service(self, service: Service, *, process: Process = "web") -> None:
        """Run something with a `start()` and a `stop()`."""
        if process == self.process:
            self._services.append(service)

    def timer(
        self, lock_key: int, job: Callable[[], Awaitable[None]], *, every_seconds: float,
        process: Process = "web",
    ) -> None:
        """Run a job that touches nobody's content on an interval."""
        self.service(
            ReconciliationTimer(self.services.db, lock_key, job, every_seconds), process=process,
        )

    def person_timer(
        self, name: str, lock_key: int, job: PersonJob, *, every_seconds: float,
        process: Process = "web",
    ) -> None:
        """Run a job for each unlocked person on an interval, and for somebody
        whose keys arrive at once (`people.py`)."""
        self.service(
            PersonTimer(self.services.db, name, lock_key, job, every_seconds), process=process,
        )

    def journal(
        self, name: str, handle: Handle, *, types: Sequence[str],
        catch_up: CatchUp | None = None, replays: bool = False, process: Process = "web",
    ) -> None:
        """React to changes PostIMAP made or carried out (`journal.py`)."""
        if process == self.process:
            self.journal_readers.add(
                name, handle, types=types, catch_up=catch_up, replays=replays,
            )

    def on_change(self, handler: EventHandler, *, process: Process = "web") -> None:
        """Be told of a change the moment it happens, if somebody listens then:
        for what is only worth saying now, like a live update to a client.
        Nobody's content is open. Anything that acts uses `journal`."""
        if process == self.process:
            self.change_handlers.append(handler)

    def on_reconnect(self, handler: ReconnectHandler) -> None:
        """Be told that changes may have gone by unheard (web process)."""
        if self.process == "web":
            self.reconnect_handlers.append(handler)

    def queue(
        self, name: str, table: Table, worker_body: WorkerBody, *,
        circuit_name: str | Callable[[], str] | None = None, process: Process = "web",
    ) -> WorkQueue:
        """Register a work queue (`queue/`). Its workers run in `process`; the
        others know it too, so that the web process can show and pause it."""
        return self.services.queues.register(
            name, table, worker_body, circuit_name=circuit_name,
            runs_here=process == self.process,
        )

    def search_operation(self, name: str, answer: SearchOperation) -> None:
        """Answer `processes.search.ask(scope, name, ...)` in the search
        processes: given the asker's scope with their content open and the
        arguments, returns what goes back as JSON."""
        if self.process == "search":
            self.search_operations[name] = answer

    async def _nudge_readers(self, _event: PostimapEvent) -> None:
        self.journal_readers.nudge()

    async def start(self) -> None:
        """Start everything, in the order it was registered."""
        everything: list[Service] = [*self._services, self.journal_readers]
        if self.process != "search":
            everything = [self.services.queues, *everything, self._listener()]
        for service in everything:
            await service.start()
            self._started.append(service)

    def _listener(self) -> Service:
        listener = PostimapListener(
            parse_dsn_from_sqlalchemy_url(self.services.config.database.url)
        )
        for handler in self.change_handlers:
            listener.add_handler(handler)
        for reconnected in self.reconnect_handlers:
            listener.add_reconnect_handler(reconnected)
        return listener

    async def stop(self) -> None:
        """Stop what was started, last first. One failure stops nothing else
        from being stopped."""
        while self._started:
            service = self._started.pop()
            try:
                await service.stop()
            except Exception:
                logger.exception("Stopping background work failed")


def load_areas(background: Background) -> None:
    """Let the areas that have work in this process register it."""
    for package in pkgutil.iter_modules(mail_verdict.__path__):
        if background.process != "web" and package.name != _BESIDE_THE_WEB_PROCESS:
            continue
        name = f"mail_verdict.{package.name}.background"
        if package.ispkg and importlib.util.find_spec(name) is not None:
            importlib.import_module(name).register(background)

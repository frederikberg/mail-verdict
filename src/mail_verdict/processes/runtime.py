"""What every process of the server sets up, and takes down again."""

from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING

from mail_verdict.auth.bootstrap import ensure_owner
from mail_verdict.auth.scope import Scope
from mail_verdict.auth.ways_in import WaysIn, set_ways_in
from mail_verdict.background.registry import Background, Process, Services, load_areas
from mail_verdict.content.upgrade import bring_up_to_date
from mail_verdict.database.connection import close_database, init_database
from mail_verdict.postimap.listener import parse_dsn_from_sqlalchemy_url
from mail_verdict.processes import SEARCH_PROCESSES
from mail_verdict.push.relay import init_relay_client, reset_relay_client
from mail_verdict.push.vapid import init_vapid_key_repo, reset_vapid_key_repo
from mail_verdict.queue.manager import init_queue_manager, reset_queue_manager
from mail_verdict.queue.notify import WorkQueueNotifier
from mail_verdict.seal.keeper import KeyService, connect_keeper, set_key_service
from mail_verdict.seal.keys import Unlocked, set_unlocked
from mail_verdict.settings.credentials import (
    init_provider_credential_repo,
    reset_provider_credential_repo,
)
from mail_verdict.settings.secret_store import init_secret_repo, reset_secret_repo
from mail_verdict.settings.service import init_settings_service, reset_settings_service

if TYPE_CHECKING:
    from mail_verdict.api.event_ring import EventRing
    from mail_verdict.config import InfraConfig

logger = logging.getLogger(__name__)

# How much longer than the web process the others leave between two rounds with
# the keeper: they are told of every change, and repeating versions is its job.
_FOLLOWER_FACTOR = 5


class Runtime:
    """One process, set up."""

    def __init__(self, services: Services, keys: KeyService, background: Background) -> None:
        self.services, self.keys, self.background = services, keys, background

    @classmethod
    async def start(
        cls, config: InfraConfig, process: Process, index: int = 0,
        event_ring: EventRing | None = None,
    ) -> Runtime:
        """
        Set the process up; background work runs when this returns.

        Args:
            config: The configuration
            process: What this process is
            index: Which of the search processes
            event_ring: Live updates to clients; the web process alone has it
        """
        is_web = process == "web"
        db = await init_database(config.database)
        if is_web:
            await ensure_owner(db, config.auth.owner_subjects)
        held = Unlocked()
        set_unlocked(held)
        settings = await init_settings_service(db)
        encryption_key = config.security.encryption_key
        dsn = parse_dsn_from_sqlalchemy_url(config.database.url)
        init_relay_client(encryption_key, config.push)

        async def on_change(user_id: uuid.UUID, locked: bool) -> None:
            if is_web:
                await ways_in.note(user_id, locked)
            if locked:
                settings.forget_user(user_id)
            if event_ring is not None:
                # Nothing but the fact: a client asks again for what it shows.
                await event_ring.add(user_id, "keys.changed", {"locked": locked})

        async def on_missing(user_id: uuid.UUID) -> None:
            if event_ring is not None:
                await event_ring.add(user_id, "keys.wanted", {})

        async def upgrade(user_id: uuid.UUID) -> bool:
            return await bring_up_to_date(db, await Scope.for_user(db, user_id))

        client, listener = await connect_keeper(config.keeper, _port_index(process, index))
        keys = KeyService(
            db, client, held, dsn=dsn, listener=listener,
            interval_seconds=config.keeper.repeat_seconds * (1 if is_web else _FOLLOWER_FACTOR),
            prepare=settings.load_user, upgrade=upgrade if is_web else None,
            on_change=on_change, on_missing=on_missing, reports_set_back=is_web,
        )
        set_key_service(keys)
        ways_in = WaysIn(db, keys, encryption_key, event_ring)
        if is_web:
            set_ways_in(ways_in)
        notifier = WorkQueueNotifier(dsn)
        await notifier.start()
        services = Services(
            config=config, db=db, settings=settings,
            credentials=init_provider_credential_repo(db, encryption_key),
            secrets=init_secret_repo(db),
            vapid=init_vapid_key_repo(db, encryption_key),
            queues=init_queue_manager(
                db, reserved_for_requests=config.database.reserved_for_requests,
            ),
            notifier=notifier, event_ring=event_ring,
        )
        background = Background(services, process)
        load_areas(background)
        # Before the first request and the first job, so that a restart locks
        # nobody out for a moment.
        await keys.start()
        if is_web:
            await ways_in.recall_locked_since()
            await services.vapid.make_if_missing()
        await background.start()
        logger.info("Process ready", extra={"role": process})
        return cls(services, keys, background)

    async def stop(self) -> None:
        """Take everything down, the keys and the database last."""
        await self.background.stop()
        await self.services.notifier.stop()
        await self.keys.stop()
        set_key_service(None)
        set_ways_in(None)
        reset_queue_manager()
        reset_relay_client()
        reset_vapid_key_repo()
        reset_secret_repo()
        reset_provider_credential_repo()
        reset_settings_service()
        await close_database()


def _port_index(process: Process, index: int) -> int:
    """This process's place in `keeper.recipient_ports`."""
    return {"web": 0, "search": 1 + index, "writer": 1 + SEARCH_PROCESSES}[process]

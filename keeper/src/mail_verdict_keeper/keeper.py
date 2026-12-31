"""One copy of the keeper: what it answers, and how copies keep each other filled.

The keeper knows no database. Callers hand it what they read there (a person's version, ways in,
wrapped keys, tagged entries) and store what it hands back. docs/protocol.md describes every
request.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx

from mail_verdict_keeper import sealing
from mail_verdict_keeper.gate import Caller, Gate, RefusedError
from mail_verdict_keeper.memory import Arena, Secret
from mail_verdict_keeper.notice import say
from mail_verdict_keeper.recipient import Recipient
from mail_verdict_keeper.sealing import KEY, Opener, b64, unb64
from mail_verdict_keeper.store import OutdatedError, Store, Version
from mail_verdict_keeper.wire import NUDGE, addresses, ask

SLOTS = 4096
"""32 bytes each: one per person key held, and room for the operations in flight."""
FILL_ROUNDS = 5
FILL_PAUSE = 0.5
SYNC_KINDS = {"account"}
"""The kinds of wrapped key the sync service gets. The app gets every kind."""
SECRET_BYTES = range(15, 65)
"""A way in's secret: a Mail Key's 120 bits at least."""

Body = dict[str, Any]


class AnswerError(Exception):
    """An answer other than 200."""

    def __init__(self, status: int, state: str) -> None:
        """`state` is what the caller reads."""
        super().__init__(state)
        self.status, self.state = status, state


class Keeper:
    """One copy."""

    def __init__(self, gate: Gate, peers: list[str], copies: int, port: int, pull_every: float):
        """Start empty, with a key pair of its own that devices seal their secrets to.

        `peers` are host:port names behind which all `copies` copies are found, this one
        included; `port` is where this copy listens.
        """
        self.arena = Arena(SLOTS)
        sealing.self_test(self.arena)
        self.store = Store(self.arena)
        self.gate, self.peers, self.copies, self.port = gate, peers, copies, port
        self.pull_every = pull_every
        self.boot = secrets.token_hex(8)
        self.transport = sealing.random_pair(self.arena)
        self.recipient = Recipient(self.arena, port)
        self.filled = copies == 1
        self.http = httpx.AsyncClient()
        self._compared = time.monotonic()

    # --- copies ----------------------------------------------------------------------------

    async def pull(self) -> list[str]:
        """Fetch what the other copies hold and this one lacks; what each of them answered."""
        answers = await asyncio.gather(*(self._pull_from(a) for a in await addresses(self.peers)))
        self._compared = time.monotonic()
        return [answer for answer in answers if answer != "self"]

    async def awake(self) -> None:
        """A copy that was frozen compares with the others before it answers anybody."""
        if self.copies > 1 and time.monotonic() - self._compared > 3 * self.pull_every:
            await self.pull()

    async def _pull_from(self, address: tuple[str, int]) -> str:
        """One copy: "filled", "filling", "refused", "silent", or "self"."""
        body = {
            "boot": self.boot,
            "public": b64(self.recipient.public),
            "port": self.port,
            "newest": self.store.newest,
            "have": [[person, *version] for person, version in self.store.all()],
        }
        try:
            status, reply = await ask(self.http, self.gate, address, "/peer/pull", body, NUDGE)
        except httpx.HTTPError:
            return "silent"
        except RefusedError as error:
            say(f"a copy refuses to hand over to this one: {error}")
            return "refused"
        if status != 200:
            say(f"a copy does not hand over to this one: {status} {reply.get('state')}")
            return "refused"
        if reply["boot"] == self.boot:
            return "self"
        self._learn(reply["newest"])
        header = json.loads(reply["keys"])
        if header:
            info = sealing.handover_info(reply["keys"])
            with self.recipient.open(unb64(reply["sealed"]), info).dropping() as keys:
                for index, (person, generation, name) in enumerate(header):
                    key = self.arena.take(KEY)
                    key.view[:] = keys.view[index * KEY : (index + 1) * KEY]
                    self.store.put(person, Version(generation, name), key)
        return "filled" if reply["filled"] else "filling"

    def _learn(self, newest: dict[str, list[Any]]) -> None:
        """Take over the versions another copy knows, where they are newer."""
        for person, version in newest.items():
            try:
                self.store.settle(person, Version(int(version[0]), str(version[1])))
            except OutdatedError:
                pass

    async def spread(self) -> int:
        """Have every other copy pull now; how many copies hold the news, this one included."""
        if self.copies == 1:
            return 1

        async def nudge(address: tuple[str, int]) -> bool:
            """One copy."""
            try:
                status, reply = await ask(self.http, self.gate, address, "/peer/nudge", {}, NUDGE)
            except httpx.HTTPError, RefusedError:
                return False
            return status == 200 and reply["boot"] != self.boot and reply["pulled"]

        return 1 + sum(await asyncio.gather(*(nudge(a) for a in await addresses(self.peers))))

    async def keep_filled(self) -> None:
        """Fill this copy, then keep comparing with the others.

        Filled means: nobody holds a key this copy lacks. That is so once a filled copy has
        answered, or every other copy has; or, when some stay silent, after a few rounds. A copy
        that is refused by another one never calls itself filled: it would report people as
        locked whose keys the other copy holds.
        """
        rounds = 0
        while not self.filled:
            try:
                answers = await self.pull()
            except Exception as error:  # noqa: BLE001 -- a bad round is like copies that stay silent
                say(f"asking the other copies failed: {type(error).__name__}")
                answers = []
            rounds += 1
            heard = [answer for answer in answers if answer in ("filled", "filling")]
            complete = "filled" in answers or len(heard) >= self.copies - 1
            if "refused" not in answers and (complete or rounds >= FILL_ROUNDS):
                self.filled = True
                say(f"keeper {self.boot} is filled: {len(self.store.all())} keys from other copies")
            else:
                await asyncio.sleep(FILL_PAUSE)
        while self.copies > 1:
            await asyncio.sleep(self.pull_every)
            try:
                await self.pull()
            except Exception as error:  # noqa: BLE001 -- the loop must outlive any one bad round
                say(f"comparing with the other copies failed: {type(error).__name__}")

    async def peer_pull(self, caller: Caller, body: Body) -> Body:
        """Another copy asks for what it lacks. Works while this copy is still being filled."""
        self._only(caller, "keeper")
        if body["boot"] == self.boot:
            return {"boot": self.boot}
        public = await self.gate.recipient(caller, unb64(body["public"]), int(body["port"]))
        self._learn(body["newest"])
        have = {tuple(entry) for entry in body["have"]}
        missing = [
            (person, version, key)
            for (person, version), key in self.store.all().items()
            if (person, *version) not in have
        ]
        header = json.dumps([[person, *version] for person, version, _ in missing])
        reply = {
            "boot": self.boot,
            "filled": self.filled,
            "newest": self.store.newest,
            "keys": header,
            "sealed": "",
        }
        if missing:
            keys = [key for *_, key in missing]
            reply["sealed"] = self._seal_all(keys, public, sealing.handover_info(header))
        return reply

    async def peer_nudge(self, caller: Caller, body: Body) -> Body:
        """Another copy has news: pull from that one, without waiting for any other."""
        self._only(caller, "keeper")
        news = [a for a in await addresses(self.peers) if a[0] == caller.address]
        answers = await asyncio.gather(*(self._pull_from(a) for a in news))
        return {"boot": self.boot, "pulled": any(a in ("filled", "filling") for a in answers)}

    # --- callers ---------------------------------------------------------------------------

    async def transport_key(self, caller: Caller, body: Body) -> Body:
        """What a device seals its secret to. It belongs to this copy, until this copy restarts."""
        self._only(caller, "app")
        return {
            "copy": self.boot,
            "hybrid": b64(sealing.public_half(self.transport)),
            "x25519": b64(sealing.x25519_half(self.transport)),
        }

    async def create(self, caller: Caller, body: Body) -> Body:
        """A new person key with its first way in."""
        self._only(caller, "app")
        person = str(body["person"])
        key = self.arena.take(KEY)
        try:
            key.fill_random()
            version = Version(int(body["generation"]), sealing.key_id(self.arena, key))
            with self._pair_of(body, person, str(body["opener"])) as pair:
                public = sealing.public_half(pair)
            opener = sealing.make_opener(self.arena, str(body["opener"]), public, key, person)
            if not sealing.canary(self.arena, key, person):
                raise AnswerError(500, "sealing does not work, nothing was created")
            tagged = self._tag_all(body, person, key)
        except BaseException:
            key.drop()
            raise
        self.store.put(person, version, key)
        return {
            **version._asdict(),
            "opener": vars(opener),
            "tagged": tagged,
            "copies": await self.spread(),
        }

    async def unlock(self, caller: Caller, body: Body) -> Body:
        """Open the person key with one way in and pass it to every copy.

        Asked while the person is unlocked it changes nothing, and still says whether this way in
        opens.
        """
        self._only(caller, "app")
        person, version = str(body["person"]), self._version(body)
        await self._named(person, version)
        entry = self._entry(body["entry"])
        with self._pair_of(body, person, entry.id) as pair:
            info = sealing.opener_info(person, entry.id)
            key = sealing.unseal(self.arena, unb64(entry.sealed), pair, info)
        try:
            if key.size != KEY or sealing.key_id(self.arena, key) != version.key_id:
                raise AnswerError(422, "does not open")
            self._checked(entry, person, key)
            tagged = self._tag_all(body, person, key)
        except BaseException:
            key.drop()
            raise
        self.store.put(person, version, key)
        return {"tagged": tagged, "copies": await self.spread()}

    async def add_opener(self, caller: Caller, body: Body) -> Body:
        """Another way in, approved by one that exists: both secrets are in the request."""
        self._only(caller, "app")
        person, _, key = await self._unlocked(body)
        approver = self._checked(self._entry(body["approver"]["entry"]), person, key)
        proof = {**body["approver"], "copy": body["copy"]}
        with self._pair_of(proof, person, approver.id) as pair:
            if b64(sealing.public_half(pair)) != approver.public:
                raise AnswerError(422, "not the approving way in's secret")
        with self._pair_of(body, person, str(body["opener"])) as pair:
            public = sealing.public_half(pair)
        opener = sealing.make_opener(self.arena, str(body["opener"]), public, key, person)
        return {"opener": vars(opener), "tagged": self._tag_all(body, person, key)}

    async def drill(self, caller: Caller, body: Body) -> Body:
        """Whether a way in would open after a cold start, shown by its device while keys are held.

        An entry whose sealed key no longer opens is sealed again, for the caller to store.
        """
        self._only(caller, "app")
        person, version, key = await self._unlocked(body)
        entry = self._checked(self._entry(body["entry"]), person, key)
        with self._pair_of(body, person, entry.id) as pair:
            if b64(sealing.public_half(pair)) != entry.public:
                raise AnswerError(422, "not this way in's secret")
            try:
                info = sealing.opener_info(person, entry.id)
                with sealing.unseal(self.arena, unb64(entry.sealed), pair, info).dropping() as got:
                    opens = got.size == KEY and sealing.key_id(self.arena, got) == version.key_id
            except Exception:  # noqa: BLE001 -- whatever the reason, the entry does not open
                opens = False
        if opens:
            return {"opens": True}
        say(f"a way in of person {person} did not open in a drill and was sealed again")
        repaired = sealing.make_opener(self.arena, entry.id, unb64(entry.public), key, person)
        return {"opens": False, "opener": vars(repaired)}

    async def keys(self, caller: Caller, body: Body) -> Body:
        """Unwrap keys of one person for the app or the sync service, sealed to the caller."""
        self._only(caller, "app", "sync")
        items = [(str(i["kind"]), str(i["id"]), unb64(i["key"])) for i in body["wrapped"]]
        if caller.role == "sync" and any(kind not in SYNC_KINDS for kind, _, _ in items):
            raise AnswerError(403, "not for this role")
        public = await self.gate.recipient(caller, unb64(body["public"]), int(body.get("port", 0)))
        person, _, key = await self._unlocked(body)
        header = json.dumps([person, [[kind, item_id] for kind, item_id, _ in items]])
        with self.arena.scratch(max(1, len(items)) * KEY) as out:
            for index, (kind, item_id, wrapped) in enumerate(items):
                into = out.view[index * KEY : (index + 1) * KEY]
                sealing.unwrap(key, wrapped, sealing.wrapped_aad(person, kind, item_id), into)
            sealed = sealing.seal(out, public, sealing.handover_info(header)) if items else b""
        return {"keys": header, "sealed": b64(sealed)}

    async def new_keys(self, caller: Caller, body: Body) -> Body:
        """New account or data keys, returned only in wrapped form."""
        self._only(caller, "app")
        person, _, key = await self._unlocked(body)
        return {"wrapped": self._fresh(body["items"], person, key)}

    async def change(self, caller: Caller, body: Body) -> Body:
        """A new person key, sealed to every way in except the removed ones; no device takes part.

        The wrapped keys and tagged entries of the person come back under the new key, together
        with a fresh key for every item in `new`: that is "change all locks".

        The caller commits the answer where the generation is still the old one. Until then the
        old key serves; whichever of two changes at once is committed, the other one is dropped.
        The copies have the new key before the caller does, so that the loss of this copy between
        answer and commit locks nobody out.
        """
        self._only(caller, "app")
        person, version, old = await self._unlocked(body)
        removed = {str(opener_id) for opener_id in body["remove"]}
        kept = [
            opener
            for opener in (self._checked(self._entry(e), person, old) for e in body["openers"])
            if opener.id not in removed
        ]
        if not kept:
            raise AnswerError(422, "no way in would be left")
        tagged = self._tagged(body, person, old)
        new = self.arena.take(KEY)
        try:
            new.fill_random()
            changed = Version(version.generation + 1, sealing.key_id(self.arena, new))
            openers = [
                sealing.make_opener(self.arena, o.id, unb64(o.public), new, person) for o in kept
            ]
            wrapped = []
            with self.arena.scratch(KEY) as inner:
                for item in body["wrapped"]:
                    aad = sealing.wrapped_aad(person, str(item["kind"]), str(item["id"]))
                    sealing.unwrap(old, unb64(item["key"]), aad, inner.view)
                    key = b64(sealing.wrap(new, inner, aad))
                    wrapped.append({"kind": item["kind"], "id": item["id"], "key": key})
            wrapped += self._fresh(body["new"], person, new)
            if not sealing.canary(self.arena, new, person):
                raise AnswerError(500, "sealing does not work, nothing was changed")
            retagged = [self._tag(entry, person, new) for entry in tagged]
        except BaseException:
            new.drop()
            raise
        self.store.put(person, changed, new)
        return {
            **changed._asdict(),
            "openers": [vars(opener) for opener in openers],
            "wrapped": wrapped,
            "tagged": retagged,
            "copies": await self.spread(),
        }

    async def check(self, caller: Caller, body: Body) -> Body:
        """Whether a person's rows, as read back from the database, will serve after a cold start.

        Covers ways in, wrapped keys and tagged entries as stored. That a device still has the
        right secret is shown by that device: `drill`.
        """
        self._only(caller, "app")
        person, _, key = await self._unlocked(body)
        openers = [self._checked(self._entry(e), person, key) for e in body["openers"]]
        self._tagged(body, person, key)
        with self.arena.scratch(KEY) as inner:
            for item in body["wrapped"]:
                aad = sealing.wrapped_aad(person, str(item["kind"]), str(item["id"]))
                sealing.unwrap(key, unb64(item["key"]), aad, inner.view)
        if not sealing.canary(self.arena, key, person):
            raise AnswerError(500, "sealing does not work")
        return {"openers": [opener.id for opener in openers]}

    async def check_tags(self, caller: Caller, body: Body) -> Body:
        """Which of the entries given carry the tag the person key makes for them."""
        self._only(caller, "app")
        person, _, key = await self._unlocked(body)
        return {
            "valid": [
                secrets.compare_digest(self._tag(entry, person, key)["tag"], str(entry["tag"]))
                for entry in body["tagged"]
            ]
        }

    async def state(self, caller: Caller, body: Body) -> Body:
        """The versions in the database, answered with who is unlocked here.

        Sent to every copy every few seconds, it is also how a copy that missed a key change
        learns of it.
        """
        self._only(caller, "app", "sync")
        answer = {}
        for person, version in body["persons"].items():
            try:
                held = await self._named(person, Version(int(version[0]), str(version[1])))
                answer[person] = "open" if held else "locked"
            except OutdatedError:
                answer[person] = "outdated"
        return {"copy": self.boot, "filled": self.filled, "persons": answer}

    # --- parts -----------------------------------------------------------------------------

    @staticmethod
    def _only(caller: Caller, *roles: str) -> None:
        """Refuse every other role."""
        if caller.role not in roles:
            raise AnswerError(403, "not for this role")

    @staticmethod
    def _version(body: Body) -> Version:
        """The version the caller read from the database."""
        return Version(int(body["generation"]), str(body["key_id"]))

    async def _named(self, person: str, version: Version) -> Secret | None:
        """The key under the version a caller read from the database, if this copy holds it.

        A version newer than the one known here means a key change was committed. The other
        copies hear of it before the caller gets an answer, so that none of them goes on serving
        the version before it.
        """
        known = self.store.newest.get(person)
        key = self.store.get(person, version)
        if known is not None and known != version:
            await self.spread()
        return key

    async def _unlocked(self, body: Body) -> tuple[str, Version, Secret]:
        """The person's key, or the reason there is none."""
        person, version = str(body["person"]), self._version(body)
        key = await self._named(person, version)
        if key is None:
            raise AnswerError(423, "locked") if self.filled else AnswerError(503, "filling")
        return person, version, key

    @contextmanager
    def _pair_of(self, body: Body, person: str, opener_id: str) -> Iterator[Secret]:
        """The key pair of the secret a device sealed to this copy's transport key."""
        if body["copy"] != self.boot:
            raise AnswerError(421, "sealed to another copy")
        info = sealing.secret_info(person, opener_id)
        classic = bool(body.get("classic", False))
        sealed = unb64(body["secret"])
        with sealing.unseal(self.arena, sealed, self.transport, info, classic).dropping() as secret:
            if secret.size not in SECRET_BYTES:
                raise AnswerError(422, "does not open")
            with sealing.opener_pair(self.arena, secret, person).dropping() as pair:
                yield pair

    @staticmethod
    def _entry(entry: Body) -> Opener:
        """A way in as the caller read it from the database."""
        return Opener(
            str(entry["id"]), str(entry["public"]), str(entry["sealed"]), str(entry["tag"])
        )

    def _checked(self, entry: Opener, person: str, key: Secret) -> Opener:
        """The entry, once its tag shows that it was made with this person key."""
        value = f"{entry.public}.{entry.sealed}"
        expected = sealing.tag(self.arena, key, person, "opener", entry.id, value)
        if not secrets.compare_digest(expected, entry.tag):
            raise AnswerError(422, f"way in '{entry.id}' was changed")
        return entry

    def _tag(self, entry: Body, person: str, key: Secret) -> Body:
        """One entry of the caller's own kind, with the tag the person key makes for it."""
        kind, entry_id, value = str(entry["kind"]), str(entry["id"]), str(entry["value"])
        if kind == "opener":
            raise AnswerError(400, "malformed")
        tag = sealing.tag(self.arena, key, person, kind, entry_id, value)
        return {"kind": kind, "id": entry_id, "value": value, "tag": tag}

    def _tag_all(self, body: Body, person: str, key: Secret) -> list[Body]:
        """Tags for the entries that come with a request in which a way in proved itself."""
        return [self._tag(entry, person, key) for entry in body.get("tag", [])]

    def _tagged(self, body: Body, person: str, key: Secret) -> list[Body]:
        """The tagged entries of a request, once every tag is the person key's."""
        for entry in body["tagged"]:
            expected = self._tag(entry, person, key)["tag"]
            if not secrets.compare_digest(expected, str(entry["tag"])):
                raise AnswerError(422, f"entry '{entry['id']}' was changed")
        return list(body["tagged"])

    def _fresh(self, items: list[Body], person: str, key: Secret) -> list[Body]:
        """A new random key for every item, wrapped under the person key."""
        wrapped = []
        with self.arena.scratch(KEY) as fresh:
            for item in items:
                kind, item_id = str(item["kind"]), str(item["id"])
                fresh.fill_random()
                made = sealing.wrap(key, fresh, sealing.wrapped_aad(person, kind, item_id))
                wrapped.append({"kind": kind, "id": item_id, "key": b64(made)})
        return wrapped

    def _seal_all(self, keys: list[Secret], public: bytes, info: bytes) -> str:
        """Several keys in one message."""
        with self.arena.scratch(len(keys) * KEY) as out:
            for index, key in enumerate(keys):
                out.view[index * KEY : (index + 1) * KEY] = key.view
            return b64(sealing.seal(out, public, info))

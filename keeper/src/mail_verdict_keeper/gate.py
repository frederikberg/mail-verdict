"""Who is calling, and where keys for that caller may go.

A keeper answers three roles: `app` and `sync` ask for keys, `keeper` is another copy. How a caller
proves its role depends on the platform: `SharedSecretGate` here, `KubernetesGate` in kube.py.

Neither guards against replay, and none is needed: a repeated request only ever gets keys sealed
to the public key the gate accepted for that caller, and versions never go back.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import NamedTuple, Protocol

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, hmac

ROLE_HEADER = "x-keeper-role"
MAC_HEADER = "x-keeper-mac"
ROLES = ("keeper", "app", "sync")


class RefusedError(Exception):
    """The caller could not prove who it is, or the answer is not from a keeper."""


class UnavailableError(Exception):
    """Nothing can be said about the caller right now; another copy may know it."""


class Caller(NamedTuple):
    """A caller whose role is proven."""

    role: str
    address: str
    """The host its key was proven for and other copies are reached at."""
    pod: str
    """The pod's uid on Kubernetes, empty elsewhere."""


class ClientGate(Protocol):
    """What a process needs to call a keeper."""

    def sign_request(self, path: str, body: bytes) -> dict[str, str]:
        """Headers that prove a request of this process."""

    def check_reply(self, headers: dict[str, str], request: bytes, reply: bytes) -> None:
        """RefusedError unless the reply can be trusted as far as this platform allows."""


class Gate(ClientGate, Protocol):
    """What a keeper needs to answer callers."""

    async def caller(self, path: str, headers: dict[str, str], body: bytes, remote: str) -> Caller:
        """The caller, RefusedError, or UnavailableError."""

    async def recipient(self, caller: Caller, public: bytes, port: int) -> bytes:
        """The public key that keys for this caller are sealed to, or RefusedError."""

    def sign_reply(self, caller: Caller, request: bytes, reply: bytes) -> dict[str, str]:
        """Headers that prove a reply to the caller."""


class SharedSecretGate:
    """One secret file per role in one folder; a process has the files of the roles it deals with.

    A keeper has all three, the app `app`, the sync service `sync`. Every request and reply
    carries a MAC under the caller's secret, so whoever holds the `keeper` file can pull every key.
    """

    def __init__(self, folder: Path, own_role: str) -> None:
        """Read the files that are there."""
        self._secrets = {
            role: (folder / role).read_bytes().strip() for role in ROLES if (folder / role).exists()
        }
        self.folder, self._role = folder, own_role
        if own_role not in self._secrets:
            raise ValueError(f"{folder} has no file '{own_role}'")
        if any(len(secret) < 32 for secret in self._secrets.values()):
            raise ValueError(f"every role secret in {folder} needs at least 32 characters")

    def _mac(self, role: str, *parts: bytes) -> hmac.HMAC:
        """A MAC over parts whose boundaries cannot shift."""
        mac = hmac.HMAC(self._secrets[role], hashes.SHA256())
        for part in parts:
            mac.update(hashlib.sha256(part).digest())
        return mac

    def _check(self, role: str, given: str, *parts: bytes) -> None:
        """Compare in constant time."""
        try:
            self._mac(role, *parts).verify(bytes.fromhex(given))
        except (InvalidSignature, ValueError, KeyError) as error:
            raise RefusedError("not authenticated") from error

    async def caller(self, path: str, headers: dict[str, str], body: bytes, remote: str) -> Caller:
        """The role whose secret made the MAC."""
        role = headers.get(ROLE_HEADER, "")
        self._check(role, headers.get(MAC_HEADER, ""), b"request", path.encode(), body)
        return Caller(role, remote, "")

    async def recipient(self, caller: Caller, public: bytes, port: int) -> bytes:
        """The MAC covers the key named in the request, so it is the caller's."""
        return public

    def sign_reply(self, caller: Caller, request: bytes, reply: bytes) -> dict[str, str]:
        """Under the caller's own secret, bound to its request."""
        return {MAC_HEADER: self._mac(caller.role, b"reply", request, reply).finalize().hex()}

    def sign_request(self, path: str, body: bytes) -> dict[str, str]:
        """Under this process's own secret."""
        mac = self._mac(self._role, b"request", path.encode(), body).finalize().hex()
        return {ROLE_HEADER: self._role, MAC_HEADER: mac}

    def check_reply(self, headers: dict[str, str], request: bytes, reply: bytes) -> None:
        """Under this process's own secret."""
        self._check(self._role, headers.get(MAC_HEADER, ""), b"reply", request, reply)


class TokenGate:
    """A process on Kubernetes names itself with the service-account token mounted for the keeper.

    The file is read for every request, since the kubelet replaces it. A reply carries no proof:
    what a false keeper could do with that is in docs/kubernetes.md.
    """

    def __init__(self, token_file: Path) -> None:
        """`token_file` is the projected token whose audience is the keeper's."""
        self._token_file = token_file

    def sign_request(self, path: str, body: bytes) -> dict[str, str]:
        """The token as a bearer."""
        return {"authorization": f"Bearer {self._token_file.read_text().strip()}"}

    def check_reply(self, headers: dict[str, str], request: bytes, reply: bytes) -> None:
        """Nothing to check."""

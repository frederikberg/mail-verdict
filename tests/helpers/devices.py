"""
A phone, a browser and an agent as the server meets them: what each holds, and
what it sends with a request. docs/unlock.md is what they follow.

A phone seals its secret to the keeper's transport key itself; a browser keeps
whatever cookies the server sets and sends them back by path, as a real one
does (and as an HTTP client's own cookie jar would not over plain http, since
they are `Secure`).
"""

from __future__ import annotations

import os
import uuid
from http.cookies import SimpleCookie
from typing import Any

import httpx
from mail_verdict_keeper import sealing
from mail_verdict_keeper.memory import Arena
from mail_verdict_keeper.sealing import b64, unb64

_arena = Arena(8)


class Device:
    """Anything that signs in and calls the server."""

    # Off for a server that made its own certificate, which a real device never
    # meets: it talks to the proxy in front.
    verify = True

    def __init__(self, url: str, token: str) -> None:
        """
        Args:
            url: The server
            token: The sign-in it sends as a bearer token
        """
        self.url, self.token = url, token

    def _headers(self, path: str) -> dict[str, str]:
        return {}

    def _took(self, reply: httpx.Response) -> None:
        return None

    async def call(
        self, method: str, path: str, body: Any = None, *, signed_in: bool = True,
    ) -> httpx.Response:
        """One request, with what the device holds."""
        headers = self._headers(path)
        if signed_in:
            headers["Authorization"] = f"Bearer {self.token}"
        async with httpx.AsyncClient(timeout=60, verify=self.verify) as client:
            reply = await client.request(method, f"{self.url}{path}", json=body, headers=headers)
        self._took(reply)
        return reply


class Phone(Device):
    """A phone app: its own secret, sealed for every request that shows it."""

    def __init__(self, url: str, token: str) -> None:
        super().__init__(url, token)
        self.opener_id, self.secret = uuid.uuid4(), os.urandom(32)
        self.user_id: str | None = None
        self.session: str | None = None

    @property
    def headers(self) -> dict[str, str]:
        """What it sends beside its sign-in."""
        return {"X-Device-Session": self.session} if self.session else {}

    def _headers(self, path: str) -> dict[str, str]:
        return self.headers

    async def sealed(self, copy: str | None = None, *, classic: bool = False) -> dict[str, Any]:
        """Its way in and its secret, sealed to the keeper's transport key."""
        if self.user_id is None:
            self.user_id = (await self.call("GET", "/api/me")).json()["user_id"]
        query = f"?copy={copy}" if copy else ""
        asked = await self.call("GET", f"/api/unlock/transport{query}", signed_in=False)
        transport = asked.json()
        info = sealing.secret_info(self.user_id, str(self.opener_id))
        with _arena.scratch(len(self.secret)) as plain:
            plain.view[:] = self.secret
            made = (
                sealing.seal_classic(plain, unb64(transport["x25519"]), info) if classic
                else sealing.seal(plain, unb64(transport["hybrid"]), info)
            )
        return {
            "opener_id": str(self.opener_id), "copy": transport["copy"], "secret": b64(made),
            "classic": classic,
        }

    async def set_up(self, path: str = "/api/unlock/setup", **more: Any) -> httpx.Response:
        """Set up, or be let in by whatever `more` carries; keeps the session."""
        reply = await self.call(
            "POST", path, {"kind": "phone", "label": "a phone", **await self.sealed(), **more},
        )
        if reply.status_code == 200:
            self.session = reply.json().get("session")
        return reply

    async def unlock(self, *, session: bool = True, classic: bool = False) -> httpx.Response:
        """Unlock the server as the app or its notification extension does:
        with the secret alone, no sign-in."""
        reply = await self.call(
            "POST", "/api/unlock", {**await self.sealed(classic=classic), "session": session},
            signed_in=False,
        )
        if reply.status_code == 200 and reply.json()["sessions"]:
            self.session = reply.json()["sessions"][0]["session"]
        return reply

    async def proof(self, copy: str | None = None) -> dict[str, Any]:
        """The secret shown again for a sensitive step."""
        return {"proof": await self.sealed(copy)}


class Browser(Device):
    """A browser profile: it holds nothing but the cookies it was given."""

    def __init__(self, url: str, token: str) -> None:
        super().__init__(url, token)
        self.cookies: dict[str, tuple[str, str, str]] = {}

    def _headers(self, path: str) -> dict[str, str]:
        sent = [
            f"{name}={value}" for name, (value, cookie_path, _) in self.cookies.items()
            if path == cookie_path or path.startswith(cookie_path.rstrip("/") + "/")
        ]
        return {"Cookie": "; ".join(sent)} if sent else {}

    def _took(self, reply: httpx.Response) -> None:
        for header in reply.headers.get_list("set-cookie"):
            for name, morsel in SimpleCookie(header).items():
                assert morsel["httponly"] and morsel["secure"], header
                assert morsel["samesite"].lower() == "strict", header
                if morsel["max-age"] == "0" or not morsel.value:
                    self.cookies.pop(name, None)
                else:
                    self.cookies[name] = (morsel.value, morsel["path"], morsel["max-age"])

    async def set_up(self, path: str = "/api/unlock/setup", **more: Any) -> httpx.Response:
        """Set up, or be let in by whatever `more` carries."""
        return await self.call("POST", path, {"kind": "browser", "label": "a browser", **more})

    async def unlock(self, *, session: bool = True) -> httpx.Response:
        """Unlock with whatever cookies there are, no sign-in."""
        return await self.call("POST", "/api/unlock", {"session": session}, signed_in=False)


class Agent(Device):
    """A machine client with an agent key."""

    def __init__(self, url: str, token: str, agent_key: str | None = None) -> None:
        super().__init__(url, token)
        self.agent_key = agent_key

    def _headers(self, path: str) -> dict[str, str]:
        return {"X-Agent-Key": self.agent_key} if self.agent_key else {}

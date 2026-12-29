"""
Everything a person holds, used against a running server and then looked for:
a phone's and a browser's secret and session, the Mail Key, an agent key, and
the ticket a proof is answered with. None of them may be readable anywhere,
as none of their content may.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import httpx

from mail_verdict.auth import mail_key
from tests.helpers.devices import Agent, Browser, Phone
from tests.helpers.enrolment import WayIn
from tests.leaks.marks import Marks

# Refuses every key but the person's own as malformed, so only `Person` gets
# past its form.
PROVEN_HERE = "POST /api/unlock/mail-key/prove"


class Person:
    """One person's devices."""

    def __init__(
        self, url: str, user_id: uuid.UUID, mint: Callable[[], str], way_in: WayIn, marks: Marks,
    ) -> None:
        """
        Args:
            url: The server
            user_id: The person
            mint: A new sign-in of theirs
            way_in: What their phone was set up with
            marks: The run's marks; every secret is added
        """
        self._url, self._mint, self._marks = url, mint, marks
        self._user_id = user_id
        self.phone = self._new_phone()
        self.phone.opener_id, self.phone.secret = way_in.opener_id, way_in.secret
        self.agent: Agent | None = None

    async def use_everything(self, access_key: str, access_key_sign_in: str) -> None:
        """
        Every way in is made, proven and used, and shown wrongly once.

        Args:
            access_key: The subject of an access key of the person
            access_key_sign_in: A sign-in of it
        """
        phone = self.phone
        self._marks.secret("the phone's secret", phone.secret)
        _ok(await phone.unlock(classic=True))
        self._keep_session("the phone's session", phone)
        ticket = _ok(await phone.call(
            "POST", "/api/unlock/proof", {"purpose": "export", **await phone.proof()},
        ))["ticket"]
        self._marks.secret("a ticket", ticket)

        key = _ok(await phone.call("POST", "/api/unlock/mail-key", await phone.proof()))["mail_key"]
        self._keep_mail_key("the Mail Key", key)
        _ok(await phone.call("POST", "/api/unlock/mail-key/prove", {"mail_key": key}))
        wrong, _ = mail_key.new()
        self._keep_mail_key("a wrong Mail Key", wrong)
        for text, status in ((wrong, 422), (wrong[:-1], 422)):
            refused = await phone.call("POST", "/api/unlock/mail-key/prove", {"mail_key": text})
            assert refused.status_code == status, refused.text

        # Two more devices: one by the Mail Key, one let in by the phone.
        browser = Browser(self._url, self._mint())
        _ok(await browser.set_up("/api/unlock/devices", mail_key=key))
        self._keep_cookies("the browser", browser)
        _ok(await browser.unlock())
        self._keep_cookies("the browser again", browser)
        second = self._new_phone()
        self._marks.secret("the second phone's secret", second.secret)
        asked = _ok(await second.set_up("/api/unlock/approvals"))
        _ok(await phone.call(
            "POST", f"/api/unlock/approvals/{asked['id']}/approve",
            {"digits": asked["digits"], **await phone.proof(asked["copy"])},
        ))
        _ok(await second.unlock())
        self._keep_session("the second phone's session", second)

        made = _ok(await phone.call(
            "POST", "/api/unlock/agent-keys", {"subject": access_key, **await phone.proof()},
        ))["agent_key"]
        self._marks.secret("the agent key", made)
        self.agent = Agent(self._url, access_key_sign_in, made)
        _ok(await self.agent.call("GET", "/api/unlock/history"))
        # Somebody else presents it: refused, and still nobody writes it down.
        refused = await Agent(self._url, self._mint(), made).call("GET", "/api/unlock/history")
        assert refused.status_code == 403, refused.text

    async def wake(self) -> None:
        """The agent's own call brings the keys back, then the phone's."""
        assert self.agent is not None
        _ok(await self.agent.call("GET", "/api/unlock/history"))
        _ok(await self.phone.unlock())
        self._keep_session("the phone's next session", self.phone)

    def _new_phone(self) -> Phone:
        phone = Phone(self._url, self._mint())
        phone.user_id = str(self._user_id)
        return phone

    def _keep_session(self, what: str, phone: Phone) -> None:
        assert phone.session is not None
        self._marks.secret(what, phone.session)

    def _keep_cookies(self, what: str, browser: Browser) -> None:
        assert len(browser.cookies) == 2, browser.cookies.keys()
        for name, (value, _, _) in browser.cookies.items():
            self._marks.secret(f"{what}'s {name.split('_')[1]} cookie", value)

    def _keep_mail_key(self, what: str, text: str) -> None:
        self._marks.secret(what, text, text.replace("-", ""), mail_key.read(text))


def _ok(reply: httpx.Response) -> Any:
    assert reply.status_code in (200, 201, 204), f"{reply.request.url}: {reply.text}"
    return reply.json() if reply.content else None

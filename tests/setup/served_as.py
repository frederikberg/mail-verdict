"""
The server for a browser: a request that brings no token acts as the person
whose token is in SERVED_AS_TOKEN. Otherwise `python -m mail_verdict`, run the
same way: `python -m tests.setup.served_as`.

Such a request is also sent by the device whose session the file
SERVED_AS_DEVICE holds, as long as there is one: without it, a browser goes
through its own set-up and shows its own cookies.

SERVED_WITHOUT_FEATURES=1 makes GET /api/me list no `features`, which is what a
phone app sees from a server older than its calendar and contacts areas.
"""

from __future__ import annotations

import os
import runpy
from pathlib import Path

from starlette.types import ASGIApp, Receive, Scope, Send

if __name__ == "__main__":
    from mail_verdict import server
    from mail_verdict.api import me
    from tests.setup.auth import inject_bearer

    shipped = server.create_app

    device = Path(os.environ["SERVED_AS_DEVICE"])

    def create_app() -> ASGIApp:
        """The shipped app behind the token and, if there is one, the device."""
        app = shipped()

        async def with_device(scope: Scope, receive: Receive, send: Send) -> None:
            if (
                scope["type"] == "http" and device.exists()
                and not any(name == b"authorization" for name, _ in scope["headers"])
            ):
                shown = (b"x-device-session", device.read_bytes())
                scope = {**scope, "headers": [*scope["headers"], shown]}
            await signed_in(scope, receive, send)

        signed_in = inject_bearer(app, os.environ["SERVED_AS_TOKEN"])
        return with_device

    if os.environ.get("SERVED_WITHOUT_FEATURES"):
        me.CALENDAR_CONTACTS_COMPLETE = False
    # `python -m mail_verdict` names its app by this attribute.
    vars(server)["create_app"] = create_app
    runpy.run_module("mail_verdict", run_name="__main__")

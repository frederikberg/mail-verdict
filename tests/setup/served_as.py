"""
The server for a browser: a request that brings no token acts as the person
whose token is in SERVED_AS_TOKEN. Otherwise `python -m mail_verdict`, run the
same way: `python -m tests.setup.served_as`.

SERVED_WITHOUT_FEATURES=1 makes GET /api/me list no `features`, which is what a
phone app sees from a server older than its calendar and contacts areas.
"""

from __future__ import annotations

import os
import runpy

from starlette.types import ASGIApp

if __name__ == "__main__":
    from mail_verdict import server
    from mail_verdict.api import me
    from tests.setup.auth import inject_bearer

    shipped = server.create_app

    def create_app() -> ASGIApp:
        """The shipped app behind the token."""
        return inject_bearer(shipped(), os.environ["SERVED_AS_TOKEN"])

    if os.environ.get("SERVED_WITHOUT_FEATURES"):
        me.CALENDAR_CONTACTS_COMPLETE = False
    # `python -m mail_verdict` names its app by this attribute.
    vars(server)["create_app"] = create_app
    runpy.run_module("mail_verdict", run_name="__main__")

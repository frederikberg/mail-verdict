"""
Unlocking, devices, the Mail Key and agent keys (api/unlock.py).

A is a set-up person with a phone of their own, like B. A step that shows a
device's secret again answers `proof_refused` here, since a case sends no
proof; what it does with one, on A's own devices and on B's, is in CHECKS.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from tests.e2e.isolation import Check, RouteCase, World
from tests.helpers.devices import Phone

_WRONG_KEY = {"mail_key": "ABCDE-FGHJK-MNPQR-STVWX-YZ234"}
_UNLOCK = "/api/unlock"


def _b_device(world: World) -> dict[str, str]:
    return {"opener_id": str(world.stack.person(world.b_subject).phone.opener_id)}


def _nobody(name: str) -> Any:
    return lambda world: {name: str(uuid.uuid4())}


ROUTE_CASES: list[RouteCase] = [
    RouteCase(f"GET {_UNLOCK}/state", "own"),
    RouteCase(f"GET {_UNLOCK}/devices", "own"),
    RouteCase(f"GET {_UNLOCK}/agent-keys", "own"),
    RouteCase(f"GET {_UNLOCK}/approvals", "own"),
    RouteCase(f"GET {_UNLOCK}/history", "own"),
    RouteCase(f"GET {_UNLOCK}/start-over", "own"),
    RouteCase(f"GET {_UNLOCK}/operator-view", "own"),
    RouteCase(
        f"PATCH {_UNLOCK}/devices/{{opener_id}}", "resource_id",
        params=_b_device, body=lambda world: {"label": "mine now"},
    ),
    RouteCase(f"DELETE {_UNLOCK}/devices/{{opener_id}}", "resource_id", params=_b_device),
    # B's agent key and waiting device are made and tried in CHECKS.
    RouteCase(
        f"DELETE {_UNLOCK}/agent-keys/{{key_id}}", "resource_id", params=_nobody("key_id"),
    ),
    RouteCase(
        f"GET {_UNLOCK}/approvals/{{approval_id}}", "own", params=_nobody("approval_id"),
    ),
    RouteCase(
        f"DELETE {_UNLOCK}/approvals/{{approval_id}}", "own", params=_nobody("approval_id"),
    ),
    RouteCase(
        f"POST {_UNLOCK}/approvals/{{approval_id}}/refuse", "resource_id",
        params=_nobody("approval_id"),
    ),
    RouteCase(
        f"POST {_UNLOCK}/approvals/{{approval_id}}/approve", "resource_id",
        params=_nobody("approval_id"), body=lambda world: {"digits": "47"},
    ),
    RouteCase(
        f"POST {_UNLOCK}/parked/{{parked_id}}/open", "resource_id",
        params=lambda world: {"parked_id": world.b_user_id}, body=lambda world: _WRONG_KEY,
    ),
    RouteCase(
        f"POST {_UNLOCK}/setup", "own", also=(409,),
        body=lambda world: {"kind": "browser", "label": "another"},
    ),
    RouteCase(
        f"POST {_UNLOCK}/approvals", "own",
        body=lambda world: {"kind": "browser", "label": "another"},
    ),
    RouteCase(
        f"POST {_UNLOCK}/devices", "own", also=(403,),
        body=lambda world: {"kind": "browser", **_WRONG_KEY},
    ),
    RouteCase(
        f"POST {_UNLOCK}/mail-key/prove", "own", also=(422,), body=lambda world: _WRONG_KEY,
    ),
    RouteCase(f"POST {_UNLOCK}/mail-key", "own", also=(403,), body=lambda world: {}),
    RouteCase(
        f"POST {_UNLOCK}/agent-keys", "own", also=(403,),
        body=lambda world: {"subject": world.b_subject},
    ),
    RouteCase(
        f"POST {_UNLOCK}/locks/change", "own", also=(403,),
        body=lambda world: {"remove": [_b_device(world)["opener_id"]]},
    ),
    RouteCase(
        f"POST {_UNLOCK}/proof", "own", also=(403,), body=lambda world: {"purpose": "drill"},
    ),
    # Confirmed, it would give A another user id under every later case.
    RouteCase(f"POST {_UNLOCK}/start-over", "own", also=(422,), body=lambda world: {}),
    RouteCase(
        f"POST {_UNLOCK}/sign-out", "own",
        after=lambda world: world.stack.person(world.a_subject).unlock(),
    ),
    RouteCase("GET /api/admin/unlock", "admin"),
    RouteCase(
        "POST /api/admin/users/{user_id}/custody", "admin",
        params=lambda world: {"user_id": world.b_user_id}, owner_also=(409,),
    ),
]




async def _nothing_of_b_s_answers_to_a(world: World) -> None:
    a, b = (world.stack.person(subject).phone for subject in (world.a_subject, world.b_subject))
    new = Phone(b.url, b.token)
    asked = (await new.set_up(f"{_UNLOCK}/approvals")).json()
    made = await b.call(
        "POST", f"{_UNLOCK}/agent-keys", {"subject": world.b_subject, **await b.proof()},
    )
    assert made.status_code == 200, made.text
    waiting, key = f"{_UNLOCK}/approvals/{asked['id']}", made.json()["id"]
    for path, own in (("approvals", asked["id"]), ("agent-keys", key),
                      ("devices", str(b.opener_id))):
        assert own in (await b.call("GET", f"{_UNLOCK}/{path}")).text
        assert own not in (await a.call("GET", f"{_UNLOCK}/{path}")).text

    # Each with A's own secret shown, so that nothing but whose it is refuses.
    tried = {
        "approve": await a.call("POST", f"{waiting}/approve", {
            "digits": asked["digits"], **await a.proof(asked["copy"]),
        }),
        "refuse": await a.call("POST", f"{waiting}/refuse"),
        "agent key": await a.call("DELETE", f"{_UNLOCK}/agent-keys/{key}"),
        "sign-in": await a.call("DELETE", f"{_UNLOCK}/devices/{world.b['sign_in_id']}"),
        "key for a sign-in": await a.call(
            "POST", f"{_UNLOCK}/agent-keys", {"subject": world.b_subject, **await a.proof()},
        ),
    }
    assert {name: reply.status_code for name, reply in tried.items()} == dict.fromkeys(tried, 404)
    assert (await a.call("GET", waiting)).json() == {"state": "expired"}
    await a.call("DELETE", waiting)
    await a.call("POST", f"{_UNLOCK}/locks/change", {
        "remove": [str(b.opener_id)], **await a.proof(),
    })

    assert (await new.call("GET", waiting)).json() == {"state": "waiting"}
    assert key in (await b.call("GET", f"{_UNLOCK}/agent-keys")).text
    assert str(b.opener_id) in (await b.call("GET", f"{_UNLOCK}/devices")).text
    assert (await new.call("DELETE", waiting)).status_code == 204
    assert (await b.call("DELETE", f"{_UNLOCK}/agent-keys/{key}")).status_code == 204


def _b_s_devices_are_b_s(client: Any, world: World) -> None:
    """A, with a set-up device and its secret, reaches none of B's."""
    asyncio.run(_nothing_of_b_s_answers_to_a(world))


CHECKS: list[Check] = [_b_s_devices_are_b_s]

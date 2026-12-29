"""Alerts, the badge, push devices and the live event stream: every alert and
device is one user's, and a stream -- live or replayed from a Last-Event-ID --
carries only its caller's events."""

from __future__ import annotations

import re
import uuid
from typing import Any

import httpx

from tests.e2e.helpers import PUSH_RELAY
from tests.e2e.isolation import RouteCase, World
from tests.helpers.live_events import live_events
from tests.setup.auth import bearer


def _b_alert(world: World) -> dict[str, str]:
    return {"alert_id": world.b["alert_id"]}


def _b_subscription(world: World) -> dict[str, str]:
    return {"subscription_id": world.b["subscription_id"]}


def _browser(world: World) -> dict[str, Any]:
    return {
        "endpoint": f"https://push.example/a-{uuid.uuid4()}", "keys": {"p256dh": "k", "auth": "a"},
    }


def _phone(world: World) -> dict[str, Any]:
    return {
        "installation_id": str(uuid.uuid4()), "relay_url": PUSH_RELAY,
        "ticket": "isolation-ticket", "content_key": "A" * 43 + "=",
    }


ROUTE_CASES: list[RouteCase] = [
    RouteCase("GET /api/alerts", "own", query=lambda world: {"limit": "200"}),
    RouteCase("GET /api/alerts/unseen-count", "own"),
    RouteCase("GET /api/alerts/badge", "own"),
    # Dismissing someone else's alert is a no-op, like dismissing one twice;
    # a_dismissal_leaves_bs_alert_alone checks B's alert is untouched.
    RouteCase("POST /api/alerts/{alert_id}/dismiss", "own", params=_b_alert),
    RouteCase("POST /api/alerts/dismiss-all", "own"),
    RouteCase(
        "POST /api/alerts/lookup", "own", body=lambda world: {"ids": [world.b["alert_id"]]},
    ),
    RouteCase("GET /api/alerts/vapid-public-key", "own"),
    RouteCase("GET /api/alerts/native-push", "own"),
    RouteCase("GET /api/alerts/subscriptions", "own"),
    RouteCase("POST /api/alerts/subscriptions", "own", body=_browser),
    RouteCase("POST /api/alerts/subscriptions/native", "own", body=_phone),
    RouteCase(
        "PATCH /api/alerts/subscriptions/{subscription_id}", "resource_id",
        params=_b_subscription, body=lambda world: {"label": "taken"},
    ),
    RouteCase(
        "DELETE /api/alerts/subscriptions/{subscription_id}", "resource_id",
        params=_b_subscription,
    ),
    RouteCase(
        "POST /api/alerts/subscriptions/{subscription_id}/test", "resource_id",
        params=_b_subscription,
    ),
    # the_stream_carries_none_of_bs_events below is what holds the stream.
    RouteCase("GET /api/events", "stream"),
]


def a_dismissal_leaves_bs_alert_alone(client: httpx.Client, world: World) -> None:
    """A dismissing B's alert, one by one or all at once, changes nothing of
    B's: B still sees it unseen, and A's own count never included it."""
    mine, theirs = bearer(world.a_token), bearer(world.b_token)
    client.post(f"/api/alerts/{world.b['alert_id']}/dismiss", headers=mine)
    client.post("/api/alerts/dismiss-all", headers=mine)

    unseen = client.get("/api/alerts", headers=theirs, params={"unseen_only": "true"})
    assert world.b["alert_id"] in {a["id"] for a in unseen.json()}, unseen.text
    assert client.get("/api/alerts/unseen-count", headers=theirs).json()["unseen"] >= 1
    assert client.get("/api/alerts/unseen-count", headers=mine).json()["unseen"] == 0


def bs_device_is_not_as_badge(client: httpx.Client, world: World) -> None:
    """A badge asked for one of B's devices is refused, not computed."""
    response = client.get(
        "/api/alerts/badge", headers=bearer(world.a_token),
        params={"subscription_id": world.b["subscription_id"]},
    )
    assert response.status_code == 403, response.text


_EVENT_ID = re.compile(r"^id: (\S+)$", re.MULTILINE)


def the_stream_carries_none_of_bs_events(client: httpx.Client, world: World) -> None:
    """A's stream, live and replayed from its Last-Event-ID, and narrowed to
    B's account by query, never carries an event of B's account, B's calendars
    or of B the user -- while A's own events, caused after them, do arrive."""
    mine, theirs = bearer(world.a_token), bearer(world.b_token)

    def happens(owner: dict[str, str], account_id: str) -> None:
        """An event of a mail account, then one of its person."""
        for path, change in (
            (f"/api/accounts/{account_id}", {"emoji": uuid.uuid4().hex[:4]}),
            ("/api/unified/views", None),
        ):
            answer = (
                client.patch(path, headers=owner, json=change) if change
                else client.post(path, headers=owner, json={"name": uuid.uuid4().hex})
            )
            assert answer.status_code in (200, 201), answer.text

    with live_events(client, theirs) as bs, live_events(client, mine) as live:
        happens(theirs, world.b_account_id)
        happens(mine, world.a_account_id)
        # B's own stream has them, so their absence from A's says something.
        bs.wait_for(world.b_account_id)
        bs.wait_for("event: folder.changed")
        live.wait_for("event: folder.changed")
        connected = _EVENT_ID.findall(live.text.split("event: connected")[0])[-1]
    with live_events(client, {**mine, "Last-Event-ID": connected}) as replayed:
        replayed.wait_for(world.a_account_id)
        replayed.wait_for("event: folder.changed")
    with live_events(client, mine, account_id=world.b_account_id) as narrowed:
        happens(theirs, world.b_account_id)
        happens(mine, world.a_account_id)
        narrowed.wait_for("event: folder.changed")

    for stream in (live, replayed, narrowed):
        assert world.b_account_id not in stream.text and world.b_user_id not in stream.text
        assert len(stream.of_type("folder.changed")) == 1, stream.text[-2000:]
    assert "event: resync" not in replayed.text


CHECKS = [
    a_dismissal_leaves_bs_alert_alone,
    bs_device_is_not_as_badge,
    the_stream_carries_none_of_bs_events,
]

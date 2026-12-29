"""
Push channels: what a device can mute (push_subscriptions.muted_channels).

The split is the web bell's Mail and System tabs: new mail on one side,
every other alert kind -- a send stuck on its way out, and any kind added
later -- on the other.

The two calendar kinds are switched per device by their own booleans
(push_subscriptions.reminders_enabled, invitations_enabled) rather than by
a channel of their own: an app rewrites muted_channels from the channels it
knows, so a third channel muted on one client would be unmuted by an older
one. An invitation stands in for the mail alert of its message, so muting
mail mutes it too; nothing but its own switch mutes a reminder.

Nothing mutes a device asking to be let in: the person is holding it.
"""

from __future__ import annotations

from typing import Literal

PushChannel = Literal["mail", "system"]
PUSH_CHANNELS: tuple[PushChannel, ...] = ("mail", "system")


def channel_for_kind(kind: str) -> PushChannel | None:
    """The channel an alert of this kind is pushed on; None for a kind no
    channel mutes."""
    if kind in ("reminder", "device_approval"):
        return None
    return "mail" if kind in ("mail", "mail_summary", "invitation") else "system"

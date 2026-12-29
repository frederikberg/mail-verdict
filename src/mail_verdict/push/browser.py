"""
Where a browser's push goes, as it is stored.

A browser's push address and its two keys are encrypted with the instance key,
not the person's: a locked person's browser has to be woken by a push so that
it can unlock the server, and sending that push needs them. The fingerprint of
the address is what makes one browser register once.
"""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Any

from mail_verdict.config.loader import get_config
from mail_verdict.core.encryption import decrypt, encrypt

if TYPE_CHECKING:
    from mail_verdict.database.models import PushSubscription


def endpoint_hash(endpoint: str) -> bytes:
    """What two registrations of one browser have in common."""
    return hashlib.sha256(endpoint.encode()).digest()


def sealed_address(endpoint: str, p256dh: str, auth: str) -> dict[str, bytes]:
    """The columns of `push_subscriptions` a browser's registration fills.

    Raises:
        EncryptionError: This server has no usable encryption key
    """
    key = get_config().security.encryption_key
    return {
        "endpoint": encrypt(endpoint, key), "endpoint_hash": endpoint_hash(endpoint),
        "p256dh": encrypt(p256dh, key), "auth": encrypt(auth, key),
    }


def open_address(sub: PushSubscription) -> dict[str, Any]:
    """The `subscription_info` a Web Push is sent with.

    Raises:
        EncryptionError: It was stored under another encryption key
    """
    assert sub.endpoint is not None and sub.p256dh is not None and sub.auth is not None
    key = get_config().security.encryption_key
    return {
        "endpoint": decrypt(sub.endpoint, key),
        "keys": {"p256dh": decrypt(sub.p256dh, key), "auth": decrypt(sub.auth, key)},
    }

"""
The Mail Key: what a person saves to get back in when no device is at hand.

120 random bits, written as 24 characters of Crockford's base32 and one check
character, in five groups: `ABCDE-FGHJK-MNPQR-STVWX-YZ234`. It is generated,
never chosen: a chosen secret is the one thing somebody with the database
could guess. What unlocks is the 15 bytes; the check character only catches a
typing mistake before anything is asked.
"""

from __future__ import annotations

import hashlib
import secrets

_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_BYTES = 15
_GROUP = 5
# Letters the alphabet leaves out, read as the digit they are mistaken for.
_LOOKALIKES = str.maketrans({"O": "0", "I": "1", "L": "1"})


class NotAMailKey(ValueError):
    """The text is not a Mail Key: wrong length, character or check character."""


def _encode(secret: bytes) -> str:
    number = int.from_bytes(secret, "big")
    return "".join(_ALPHABET[(number >> shift) & 31] for shift in range(115, -5, -5))


def _check(secret: bytes) -> str:
    return _ALPHABET[hashlib.sha256(secret).digest()[0] & 31]


def write(secret: bytes) -> str:
    """The key as a person sees it."""
    text = _encode(secret) + _check(secret)
    return "-".join(text[i:i + _GROUP] for i in range(0, len(text), _GROUP))


def new() -> tuple[str, bytes]:
    """A new Mail Key: its text and the secret it stands for."""
    secret = secrets.token_bytes(_BYTES)
    return write(secret), secret


def read(text: str) -> bytes:
    """
    The secret a typed, pasted or scanned Mail Key stands for.

    Args:
        text: The key, in any case, with or without dashes and spaces

    Raises:
        NotAMailKey: It cannot be one
    """
    plain = "".join(text.split()).replace("-", "").upper().translate(_LOOKALIKES)
    if len(plain) != 2 * _BYTES * 8 // 10 + 1 or any(c not in _ALPHABET for c in plain):
        raise NotAMailKey("not a Mail Key")
    number = 0
    for character in plain[:-1]:
        number = number << 5 | _ALPHABET.index(character)
    secret = number.to_bytes(_BYTES, "big")
    if _check(secret) != plain[-1]:
        raise NotAMailKey("not a Mail Key")
    return secret

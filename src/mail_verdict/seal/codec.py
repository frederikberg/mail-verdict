"""
The at-rest form of one value: AES-256-GCM from `cryptography`, one random
nonce per value, compressed first when that saves space.

    magic (2) | version (1) | key id (8) | nonce (12) | ciphertext | tag (16)

The first plaintext byte says how the rest is stored (`_RAW`, `_ZSTD`), so it
is authenticated with it. The associated data is the header and the column's
domain: a value copied into another column of the same person does not open.
It cannot name the row, because a column type is never told which row it is
working for -- two rows' values of one column can be swapped unnoticed by
someone who may write to the database.

The same value sealed twice gives different bytes. Equality lookups therefore
use `blind_hash`, a keyed hash stored next to the sealed column.

Both services seal and hash the same way. `tests/fixtures/seal_vectors.json`
holds values every implementation must reproduce; its format is described in
PostIMAP's consumer contract.
"""

from __future__ import annotations

import hmac
import os
from compression import zstd
from dataclasses import dataclass, field
from datetime import UTC, datetime

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from mail_verdict.seal.errors import NotSealed, SealBroken

MAGIC = b"\xa5\x5e"
VERSION = 1
KEY_ID_LEN = 8
_NONCE_LEN = 12
_TAG_LEN = 16
_PREFIX = MAGIC + bytes([VERSION])
# Where a sealed value names its key: after the bytes that mark it as sealed.
KEY_ID_OFFSET = len(_PREFIX)
_HEADER_LEN = KEY_ID_OFFSET + KEY_ID_LEN
# What sealing adds to content that is not compressed.
SEALED_OVERHEAD = _HEADER_LEN + _NONCE_LEN + 1 + _TAG_LEN

_RAW, _ZSTD = b"\x00", b"\x01"
# Below this the zstd frame costs about what it saves.
_COMPRESS_FROM = 128

BLIND_HASH_LEN = 16
# A digest stands for the content itself -- deleting the original is decided on
# it -- so it keeps its full length.
DIGEST_LEN = 32


@dataclass(frozen=True, slots=True)
class SealKey:
    """The keys of one account or one person: one seals values and is named
    by `key_id`, the other makes blind hashes and digests. They come from two
    stored secrets, because the sealing secret is replaced when a person
    changes all locks and the lookup secret is not: a hash names no key, so
    every stored hash would have to be rewritten at once."""

    key_id: bytes
    _value: bytes = field(repr=False)
    _blind: bytes = field(repr=False)

    @classmethod
    def from_secrets(cls, key_id: bytes, seal_secret: bytes, lookup_secret: bytes) -> SealKey:
        """Derive the working keys from the two stored 32-byte secrets."""
        if len(key_id) != KEY_ID_LEN or len(seal_secret) != 32 or len(lookup_secret) != 32:
            raise ValueError("a seal key needs an 8-byte id and two 32-byte secrets")
        return cls(key_id, _derive(seal_secret, b"value"), _derive(lookup_secret, b"blind"))

    @classmethod
    def generate(cls) -> SealKey:
        """A new random key."""
        return cls.from_secrets(os.urandom(KEY_ID_LEN), os.urandom(32), os.urandom(32))

    def seal(self, plaintext: bytes, domain: str, *, compress: bool = True) -> bytes:
        """Encrypt one value for the column `domain` names."""
        body = _RAW + plaintext
        if compress and len(plaintext) >= _COMPRESS_FROM:
            packed = zstd.compress(plaintext)
            if len(packed) < len(plaintext):
                body = _ZSTD + packed
        header = _PREFIX + self.key_id
        nonce = os.urandom(_NONCE_LEN)
        return header + nonce + AESGCM(self._value).encrypt(nonce, body, header + domain.encode())

    def open(self, sealed: bytes, domain: str) -> bytes:
        """Decrypt what `seal` produced for the same column.

        Raises:
            SealBroken: The value was altered or belongs to another column
        """
        header = sealed[:_HEADER_LEN]
        nonce = sealed[_HEADER_LEN:_HEADER_LEN + _NONCE_LEN]
        try:
            body = AESGCM(self._value).decrypt(
                nonce, memoryview(sealed)[_HEADER_LEN + _NONCE_LEN:], header + domain.encode(),
            )
        except InvalidTag:
            raise SealBroken(f"a value of {domain} does not authenticate") from None
        return zstd.decompress(memoryview(body)[1:]) if body[:1] == _ZSTD else body[1:]

    def blind_hash(self, value: str | bytes, domain: str, length: int = BLIND_HASH_LEN) -> bytes:
        """The keyed hash a sealed column is looked up or compared by. Equal
        values of one account give equal hashes, and those of two accounts
        never do."""
        mac = hmac.new(self._blind, domain.encode() + b"\x00", "sha256")
        mac.update(value.encode() if isinstance(value, str) else value)
        return mac.digest()[:length]


def is_sealed(stored: bytes) -> bool:
    """Whether stored bytes have the form of a sealed value. A hash or digest
    never does: it is shorter than the shortest one."""
    return len(stored) >= SEALED_OVERHEAD and stored.startswith(_PREFIX)


def key_id_of(sealed: bytes, domain: str) -> bytes:
    """Which key a stored value names.

    Raises:
        NotSealed: It is not a sealed value at all
    """
    if not is_sealed(sealed):
        raise NotSealed(f"{domain} holds a value that is not sealed")
    return bytes(sealed[len(_PREFIX):_HEADER_LEN])


def msg_key_content(
    message_id: str | None, sender: str | None, subject: str | None,
    received_at: datetime | None, size_bytes: int | None,
) -> bytes:
    """What `msg_key` is the blind hash of (domain `message.msg_key`): the
    Message-ID header with the sender, so that a forged mail reusing a known
    id is another message; without such a header, the fields of the envelope
    that survive a resync.

    Args:
        message_id: The header as stored, angle brackets included
        sender: The envelope's `from`, as stored
        subject: The envelope's `subject`
        received_at: The message's arrival time
        size_bytes: The message's size
    """
    if message_id:
        fields = [message_id, sender or ""]
    else:
        fields = [
            "", sender or "", subject or "",
            received_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if received_at else "",
            "" if size_bytes is None else str(size_bytes),
        ]
    return "\x1f".join(fields).encode()


def search_file_key(seal_secret: bytes) -> bytes:
    """The key of a person's search file. It comes from the secret that is
    replaced when they change all locks, never from the lookup secret, since
    the file holds everything in plain."""
    return _derive(seal_secret, b"search-file")


def _derive(secret: bytes, purpose: bytes) -> bytes:
    return HKDF(
        algorithm=SHA256(), length=32, salt=None, info=b"mail-verdict/seal/v1/" + purpose,
    ).derive(secret)

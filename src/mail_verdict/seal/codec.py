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
"""

from __future__ import annotations

import hmac
import os
from compression import zstd
from dataclasses import dataclass, field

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
_HEADER_LEN = len(_PREFIX) + KEY_ID_LEN
_MIN_LEN = _HEADER_LEN + _NONCE_LEN + 1 + _TAG_LEN

_RAW, _ZSTD = b"\x00", b"\x01"
# Below this the zstd frame costs about what it saves.
_COMPRESS_FROM = 128

BLIND_HASH_LEN = 16
# A digest stands for the content itself -- deleting the original is decided on
# it -- so it keeps its full length.
DIGEST_LEN = 32


@dataclass(frozen=True, slots=True)
class SealKey:
    """One account's or one person's data key, split into the two keys used:
    one seals values, the other makes blind hashes."""

    key_id: bytes
    _value: bytes = field(repr=False)
    _blind: bytes = field(repr=False)

    @classmethod
    def from_secret(cls, key_id: bytes, secret: bytes) -> SealKey:
        """Derive the working keys from a stored 32-byte secret."""
        if len(key_id) != KEY_ID_LEN or len(secret) != 32:
            raise ValueError("a seal key needs an 8-byte id and a 32-byte secret")
        return cls(key_id, _derive(secret, b"value"), _derive(secret, b"blind"))

    @classmethod
    def generate(cls) -> SealKey:
        """A new random key."""
        return cls.from_secret(os.urandom(KEY_ID_LEN), os.urandom(32))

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


def key_id_of(sealed: bytes, domain: str) -> bytes:
    """Which key a stored value names.

    Raises:
        NotSealed: It is not a sealed value at all
    """
    if len(sealed) < _MIN_LEN or not sealed.startswith(_PREFIX):
        raise NotSealed(f"{domain} holds a value that is not sealed")
    return bytes(sealed[len(_PREFIX):_HEADER_LEN])


def _derive(secret: bytes, purpose: bytes) -> bytes:
    return HKDF(
        algorithm=SHA256(), length=32, salt=None, info=b"mail-verdict/seal/v1/" + purpose,
    ).derive(secret)

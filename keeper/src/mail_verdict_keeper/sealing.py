"""Every use of cryptography in the keeper: library calls, one cipher or key object per operation.

HPKE messages are the encapsulated key followed by the ciphertext. `info` strings and associated
data are JSON lists of plain ASCII strings, so two different contexts never give the same bytes
and every platform writes them identically. docs/protocol.md has the forms, vectors/ the values.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, hmac, hpke
from cryptography.hazmat.primitives.asymmetric.mlkem import MLKEM768PrivateKey, MLKEM768PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from mail_verdict_keeper.memory import Arena, Secret

KEY = 32
_MLKEM_SEED, _MLKEM_PUBLIC, _X25519 = 64, 1184, 32
PAIR = _MLKEM_SEED + _X25519
PUBLIC = _MLKEM_PUBLIC + _X25519
_NONCE, _TAG = 12, 16

# Secret, person and the SHA-256 of the public half that must follow. Pinned, never recomputed.
VECTORS = (
    (
        bytes(range(32)),
        "person-1",
        "c5bc9070da8e7a0000707980ad78e8d7db462d0fe604b82c80fa28c17c0cb872",
    ),
    (b"\xff" * 15, "person-2", "22c92c2f3874971fbc94790e64a79046dbcf84e40ed29a5984e8f08612c8c995"),
)

HYBRID = hpke.Suite(hpke.KEM.MLKEM768_X25519, hpke.KDF.HKDF_SHA256, hpke.AEAD.CHACHA20_POLY1305)
CLASSIC = hpke.Suite(hpke.KEM.X25519, hpke.KDF.HKDF_SHA256, hpke.AEAD.CHACHA20_POLY1305)


def b64(data: bytes) -> str:
    """Binary values travel as standard base64 with padding."""
    return base64.b64encode(data).decode()


def unb64(text: str) -> bytes:
    """The bytes of a base64 value; ValueError for anything else."""
    return base64.b64decode(text, validate=True)


def context(*parts: str) -> bytes:
    """Unambiguous bytes for an HPKE info string, associated data or a MAC's input.

    Parts are limited to what every JSON writer encodes the same way.
    """
    for part in parts:
        if not (part.isascii() and part.isprintable()) or '"' in part or "\\" in part:
            raise ValueError("ids and kinds are printable ASCII without quotes or backslashes")
    return json.dumps(["mail-verdict", *parts], separators=(",", ":")).encode()


def _derive(key: Secret, out: Secret, *purpose: str) -> None:
    """HKDF-SHA256 without salt from one secret slot into another."""
    HKDF(hashes.SHA256(), out.size, None, context(*purpose)).derive_into(key.view, out.view)


# --- hybrid key pairs -------------------------------------------------------------------------


def _halves(pair: Secret) -> tuple[MLKEM768PrivateKey, X25519PrivateKey]:
    """The library's key objects for a stored pair; they live for one operation."""
    return (
        MLKEM768PrivateKey.from_seed_bytes(pair.view[:_MLKEM_SEED]),
        X25519PrivateKey.from_private_bytes(pair.view[_MLKEM_SEED:]),
    )


def opener_pair(arena: Arena, secret: Secret, person: str) -> Secret:
    """The key pair that belongs to a device's, Mail Key's or agent's secret."""
    pair = arena.take(PAIR)
    try:
        _derive(secret, pair, "opener", person)
    except BaseException:
        pair.drop()
        raise
    return pair


def random_pair(arena: Arena) -> Secret:
    """A fresh key pair, for one run of the process."""
    pair = arena.take(PAIR)
    pair.fill_random()
    return pair


def public_half(pair: Secret) -> bytes:
    """ML-KEM-768 public key, then X25519 public key: the X-Wing encoding."""
    kem, dh = _halves(pair)
    return kem.public_key().public_bytes_raw() + dh.public_key().public_bytes_raw()


def x25519_half(pair: Secret) -> bytes:
    """The public key for phones without the hybrid."""
    return _halves(pair)[1].public_key().public_bytes_raw()


def seal(plain: Secret, public: bytes, info: bytes) -> bytes:
    """HPKE to a hybrid public key; ValueError when the key is not one."""
    if len(public) != PUBLIC:
        raise ValueError("not a hybrid public key")
    recipient = hpke.MLKEM768X25519PublicKey(
        MLKEM768PublicKey.from_public_bytes(public[:_MLKEM_PUBLIC]),
        X25519PublicKey.from_public_bytes(public[_MLKEM_PUBLIC:]),
    )
    return HYBRID.encrypt(plain.view, recipient, info=info)


def seal_classic(plain: Secret, x25519_public: bytes, info: bytes) -> bytes:
    """HPKE to an X25519 public key, as a phone without the hybrid seals its secret."""
    recipient = X25519PublicKey.from_public_bytes(x25519_public)
    return CLASSIC.encrypt(plain.view, recipient, info=info)


def unseal(arena: Arena, sealed: bytes, pair: Secret, info: bytes, classic: bool = False) -> Secret:
    """Open an HPKE message into secret memory; InvalidTag when key or info do not fit."""
    kem, dh = _halves(pair)
    overhead = _TAG + (_X25519 if classic else hpke.KEM.MLKEM768_X25519.enc_length())
    out = arena.take(max(1, len(sealed) - overhead))
    try:
        if classic:
            out.fill_from(CLASSIC.decrypt(sealed, dh, info=info))
        else:
            private = hpke.MLKEM768X25519PrivateKey(kem, dh)
            out.fill_from(HYBRID.decrypt(sealed, private, info=info))
    except BaseException:
        out.drop()
        raise
    return out


def self_test(arena: Arena) -> None:
    """Refuse to run when this build would derive other openers than the stored ones were made with.

    The public halves in the database outlive every release, and the secrets they belong to are
    not there to compare with.
    """
    for secret, person, digest in VECTORS:
        with arena.scratch(len(secret)) as plain:
            plain.view[:] = secret
            with opener_pair(arena, plain, person).dropping() as pair:
                if hashlib.sha256(public_half(pair)).hexdigest() != digest:
                    raise RuntimeError(
                        "openers are derived differently than before: stored ways in would not open"
                    )


# --- the person key ---------------------------------------------------------------------------


def key_id(arena: Arena, person_key: Secret) -> str:
    """A public name for a person key, from which the key does not follow."""
    with arena.scratch(16) as out:
        _derive(person_key, out, "key id")
        return out.view.hex()


def tag(arena: Arena, person_key: Secret, person: str, kind: str, entry_id: str, value: str) -> str:
    """Authenticates one stored entry of a person: a row written without the person key has none."""
    with arena.scratch(KEY) as list_key:
        _derive(person_key, list_key, "list key", person)
        mac = hmac.HMAC(list_key.view, hashes.SHA256())
        digest = hashlib.sha256(value.encode()).hexdigest()
        mac.update(context("entry", person, kind, entry_id, digest))
        return b64(mac.finalize())


def wrap(person_key: Secret, key: Secret, aad: bytes) -> bytes:
    """AES-256-GCM of one key under the person key: nonce, ciphertext, tag."""
    nonce = os.urandom(_NONCE)
    return nonce + AESGCM(person_key.view).encrypt(nonce, key.view, aad)


def unwrap(person_key: Secret, wrapped: bytes, aad: bytes, into: memoryview) -> None:
    """Open a wrapped key straight into secret memory; InvalidTag when it does not fit."""
    if len(wrapped) != _NONCE + KEY + _TAG:
        raise ValueError("not a wrapped key")
    AESGCM(person_key.view).decrypt_into(wrapped[:_NONCE], wrapped[_NONCE:], aad, into)


def wrapped_aad(person: str, kind: str, item_id: str) -> bytes:
    """Ties a wrapped key to whose it is and what it is for."""
    return context("wrapped key", person, kind, item_id)


# --- ways in ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Opener:
    """One way in as stored: the public half of its key pair and the person key sealed to it."""

    id: str
    public: str
    sealed: str
    tag: str


def opener_info(person: str, opener_id: str) -> bytes:
    """Ties a sealed person key to the person and the way in."""
    return context("person key", person, opener_id)


def secret_info(person: str, opener_id: str) -> bytes:
    """Ties a device's sealed secret to the person and the way in."""
    return context("device secret", person, opener_id)


def make_opener(
    arena: Arena, opener_id: str, public: bytes, person_key: Secret, person: str
) -> Opener:
    """Seal the person key to one way in. Needs only the public half."""
    sealed = b64(seal(person_key, public, opener_info(person, opener_id)))
    value = f"{b64(public)}.{sealed}"
    return Opener(
        opener_id, b64(public), sealed, tag(arena, person_key, person, "opener", opener_id, value)
    )


def canary(arena: Arena, person_key: Secret, person: str) -> bool:
    """Seal the person key to a throwaway way in and open it again, as a device would."""
    with arena.scratch(KEY) as secret:
        secret.fill_random()
        with opener_pair(arena, secret, person).dropping() as pair:
            entry = make_opener(arena, "canary", public_half(pair), person_key, person)
            info = opener_info(person, entry.id)
            try:
                with unseal(arena, unb64(entry.sealed), pair, info).dropping() as opened:
                    return key_id(arena, opened) == key_id(arena, person_key)
            except InvalidTag:
                return False


def handover_info(header: str) -> bytes:
    """Ties the keys of one sealed answer to the list saying whose they are."""
    return context("hand-over", hashlib.sha256(header.encode()).hexdigest())

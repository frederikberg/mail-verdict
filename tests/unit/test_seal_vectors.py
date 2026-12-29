"""
The values both services must reproduce: `tests/fixtures/seal_vectors.json`,
whose format PostIMAP's consumer contract describes. PostIMAP runs the same
file against its own implementation.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from mail_verdict.seal import codec
from mail_verdict.seal.codec import DIGEST_LEN, SealKey, key_id_of, msg_key_content
from mail_verdict.seal.errors import NotSealed, SealBroken

VECTORS = json.loads((Path(__file__).parents[1] / "fixtures/seal_vectors.json").read_text())
KEY = SealKey.from_secrets(
    bytes.fromhex(VECTORS["keys"]["key_id"]), bytes.fromhex(VECTORS["keys"]["seal_secret"]),
    bytes.fromhex(VECTORS["keys"]["lookup_secret"]),
)


def _named(kind: str) -> list[Any]:
    return [pytest.param(vector, id=vector["name"]) for vector in VECTORS[kind]]


def test_the_working_keys_are_derived_from_the_two_secrets() -> None:
    assert KEY._value.hex() == VECTORS["keys"]["value_key"]
    assert KEY._blind.hex() == VECTORS["keys"]["blind_key"]


@pytest.mark.parametrize("vector", _named("values"))
def test_a_value_opens_and_seals_to_the_same_bytes(
    vector: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    sealed, plaintext = bytes.fromhex(vector["sealed"]), bytes.fromhex(vector["plaintext"])
    assert KEY.open(sealed, vector["domain"]) == plaintext
    assert key_id_of(sealed, vector["domain"]) == KEY.key_id
    if "nonce" in vector:
        monkeypatch.setattr(codec.os, "urandom", lambda _n: bytes.fromhex(vector["nonce"]))
        assert KEY.seal(plaintext, vector["domain"], compress=False) == sealed
    else:
        assert vector["stored"] == "zstd"
        assert KEY.open(KEY.seal(plaintext, vector["domain"]), vector["domain"]) == plaintext


@pytest.mark.parametrize("vector", _named("json_values"))
def test_a_json_value_opens_to_the_same_value(vector: dict[str, Any]) -> None:
    assert json.loads(KEY.open(bytes.fromhex(vector["sealed"]), vector["domain"])) == vector["json"]


@pytest.mark.parametrize("vector", _named("refused"))
def test_a_bad_value_is_refused(vector: dict[str, str]) -> None:
    sealed = bytes.fromhex(vector["sealed"])
    with pytest.raises((NotSealed, SealBroken)):
        key_id_of(sealed, vector["domain"])
        KEY.open(sealed, vector["domain"])


@pytest.mark.parametrize("vector", _named("hashes"))
def test_a_blind_hash(vector: dict[str, str]) -> None:
    content = bytes.fromhex(vector["content"])
    assert KEY.blind_hash(content, vector["domain"]).hex() == vector["hash"]


@pytest.mark.parametrize("vector", _named("digests"))
def test_a_digest(vector: dict[str, str]) -> None:
    content = bytes.fromhex(vector["content"])
    assert KEY.blind_hash(content, vector["domain"], DIGEST_LEN).hex() == vector["digest"]


@pytest.mark.parametrize("vector", _named("msg_keys"))
def test_a_msg_key(vector: dict[str, Any]) -> None:
    received_at = vector["received_at"] and datetime.fromisoformat(vector["received_at"])
    content = msg_key_content(
        vector["message_id"], vector["from"], vector["subject"], received_at, vector["size_bytes"],
    )
    assert content.hex() == vector["content"]
    assert KEY.blind_hash(content, "message.msg_key").hex() == vector["msg_key"]


def test_keyword_hashes_are_distinct_and_in_byte_order() -> None:
    words = VECTORS["keywords"]
    hashes = sorted({KEY.blind_hash(word, words["domain"]).hex() for word in words["keywords"]})
    assert hashes == words["hashes"]

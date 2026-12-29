"""The leak gate recognises its marks in every form content can take on the
way to a disk; a form it does not know would pass for no leak."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import zlib
from collections.abc import Callable
from compression import zstd

import pytest

from tests.leaks.marks import Marks

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("written", [
    lambda mark: f"to: {mark}@example.com".encode(),
    lambda mark: mark.upper().encode(),
    lambda mark: b"." + mark.encode("utf-16-le"),
    lambda mark: b"\\x" + mark.encode().hex().encode(),
    lambda mark: base64.b64encode(mark.encode()),
    lambda mark: base64.b64encode(b"." + mark.encode() + b" and more"),
    lambda mark: b"~~" + base64.urlsafe_b64encode(b"\xff\xfe" + mark.encode()),
    lambda mark: zstd.compress(mark.encode() * 3),
    lambda mark: zlib.compress(mark.encode()),
    lambda mark: hashlib.sha256(mark.encode()).digest(),
    lambda mark: hashlib.sha1(mark.encode()).hexdigest().encode(),
])
def test_a_mark_is_found_and_named_in_every_form(written: Callable[[str], bytes]) -> None:
    for _ in range(20):  # The word is random, and base64 depends on it.
        marks = Marks()
        for number in range(12):
            marks.new(f"place {number}")
        mark = marks.new("orders.text")
        found = [number for number, _ in marks.find_in_value(written(mark))]
        assert found and {marks.put(number) for number in found} == {"orders.text"}
        assert not list(Marks().find_in_value(written(mark)))


@pytest.mark.parametrize("written", [
    lambda raw: raw,
    lambda raw: raw.hex().encode(),
    lambda raw: base64.b64encode(b"." + raw + b"."),
    lambda raw: base64.urlsafe_b64encode(b".." + raw),
    lambda raw: f"opened with {raw!r}".encode(),
    lambda raw: json.dumps({"message": f"opened with {raw!r}"}).encode(),
])
def test_a_secret_is_found_in_every_form(written: Callable[[bytes], bytes]) -> None:
    for _ in range(50):  # Every byte value, and base64 with "+" and "/".
        marks, raw = Marks(), os.urandom(32)
        marks.secret("a device's secret", raw)
        marks.secret("another one's", os.urandom(32))
        found = {marks.put(number) for number, _ in marks.find_in_value(written(raw))}
        assert found == {"a device's secret"}

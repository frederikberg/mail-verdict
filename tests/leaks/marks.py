"""Words that stand for a person's content, each remembering where it was put."""

from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import json
import secrets
import string
import zlib
from collections.abc import Iterator
from compression import zstd

_LETTERS = string.ascii_lowercase
_NUMBER = 4


class Marks:
    """The marks of one run: a random word all of them start with, then a
    number. Looking for the word finds every mark at once; the number says
    which one it was."""

    def __init__(self) -> None:
        self._put: list[str] = []
        self._digests: dict[bytes, int] = {}
        self._secrets: list[tuple[int, str, bytes]] = []
        while True:
            self.word = "".join(secrets.choice(_LETTERS) for _ in range(12))
            self._needles = _needles(self.word)
            # Base64 writes some words with "+" or "/", which urls replace.
            if not any(b"+" in needle or b"/" in needle for _, needle in self._needles):
                break

    def new(self, where: str) -> str:
        """A mark for one place, described for whoever reads a finding."""
        number = len(self._put)
        self._put.append(where)
        mark = f"{self.word}{number:0{_NUMBER}d}"
        for algorithm in ("md5", "sha1", "sha256"):
            self._digests[hashlib.new(algorithm, mark.encode()).digest()[:16]] = number
        return mark

    def secret(self, where: str, *spellings: str | bytes) -> None:
        """
        Something the server or a device made, looked for like a mark.

        Args:
            where: What it is
            spellings: Every way it is written: a key with and without its
                dashes, and the bytes behind it
        """
        number = len(self._put)
        self._put.append(where)
        for spelling in spellings:
            raw = spelling if isinstance(spelling, bytes) else spelling.encode()
            assert len(raw) >= 12, f"{where}: too short to be told from chance"
            printed = repr(raw)[2:-1]  # As Python shows bytes, and that in a JSON line.
            forms = [
                *_forms(raw), ("text", raw.lower()), ("printed", printed.encode()),
                ("printed", json.dumps(printed)[1:-1].encode()),
            ]
            self._secrets += [(number, form, needle) for form, needle in dict.fromkeys(forms)]

    def put(self, number: int | None) -> str:
        """Where a mark was put."""
        return "content" if number is None else self._put[number]

    def find(self, data: bytes) -> Iterator[tuple[int | None, str, int]]:
        """Every mark in some bytes: its number, the form it is in and where."""
        for form, needle in self._needles:
            at = data.find(needle)
            while at >= 0:
                yield self._number(data, at, form), form, at
                at = data.find(needle, at + len(needle))
        for number, form, needle in self._secrets:
            at = data.find(needle)
            while at >= 0:
                yield number, form, at
                at = data.find(needle, at + len(needle))

    def find_in_value(self, value: bytes) -> Iterator[tuple[int | None, str]]:
        """Every mark one stored value gives away: also compressed, and as a
        hash anybody can compute, which confirms a guess."""
        for number, form, _ in self.find(value):
            yield number, form
        for form, unpack in _UNPACKERS:
            try:
                unpacked = unpack(value)
            except (zlib.error, zstd.ZstdError, ValueError, EOFError):
                continue
            for number, inner, _ in self.find(unpacked):
                yield number, f"{form}, {inner}"
        raw = value
        if len(value) in (32, 40, 64):
            with contextlib.suppress(ValueError):
                raw = bytes.fromhex(value.decode("ascii"))
        if (known := self._digests.get(raw[:16])) is not None:
            yield known, "a hash without a key"

    def _number(self, data: bytes, at: int, form: str) -> int | None:
        around = data[at:at + 96]
        try:
            if form == "text":
                digits = around[len(self.word):][:_NUMBER].decode("ascii")
            elif form == "utf-16":
                digits = around.decode("utf-16-le", "replace")[len(self.word):][:_NUMBER]
            elif form == "hex":
                digits = bytes.fromhex(
                    around[len(self.word) * 2:][:_NUMBER * 2].decode("ascii"),
                ).decode("ascii")
            else:
                digits = self._base64_number(data, at)
            number = int(digits)
        except (ValueError):
            return None
        return number if number < len(self._put) else None

    def _base64_number(self, data: bytes, at: int) -> str:
        """The text base64 stands for begins in one of four places."""
        for start in range(max(at - 4, 0), at + 1):
            piece = data[start:start + 40].translate(bytes.maketrans(b"-_", b"+/"))
            try:
                decoded = base64.b64decode(piece[:len(piece) // 4 * 4])
            except binascii.Error:
                continue
            if (found := decoded.lower().find(self.word.encode())) >= 0:
                return decoded[found + len(self.word):][:_NUMBER].decode("ascii")
        raise ValueError


_UNPACKERS = (
    ("zstd", zstd.decompress),
    ("zlib", lambda value: zlib.decompress(value, wbits=47)),
    ("deflate", lambda value: zlib.decompress(value, wbits=-15)),
)


def _needles(word: str) -> list[tuple[str, bytes]]:
    """The word in every form it is looked for in."""
    return list(dict.fromkeys(
        found for spelled in (word, word.upper(), word.capitalize())
        for found in [*_forms(spelled.encode()), ("utf-16", spelled.encode("utf-16-le"))]
    ))


def _forms(raw: bytes) -> list[tuple[str, bytes]]:
    """Bytes as they are, as hex, and as base64 wherever they begin in it."""
    forms = [("text", raw), ("hex", raw.hex().encode()), ("hex", raw.hex().upper().encode())]
    for shift in range(3):
        # The characters that hold no bit of what stands before or after.
        encoded = base64.b64encode(bytes(shift) + raw)
        first, last = -(-shift * 8 // 6), (shift + len(raw)) * 8 // 6
        core = encoded[first:last]
        forms += [("base64", core), ("base64", core.translate(bytes.maketrans(b"+/", b"-_")))]
    return forms

"""How text is compared: without case and accents, word by word, the way the
word index's own tokenizer does it."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from functools import lru_cache

_WORD = re.compile(r"[^\W_]+")
_WINDOW = 60
_EXCERPT = 140


@lru_cache(maxsize=4096)
def _fold_char(char: str) -> str:
    """One character for one, so that places in the text stay the same."""
    return unicodedata.normalize("NFD", char)[0].lower()[:1] or char


def fold(text: str) -> str:
    """The text without case and accents, as long as it was."""
    return text.lower() if text.isascii() else "".join(map(_fold_char, text))


def words_of(text: str) -> list[str]:
    """The words of a text, folded."""
    return _WORD.findall(fold(unicodedata.normalize("NFC", text)))


def distinct_words(texts: Iterable[str]) -> set[str]:
    """The different words of some texts, folded. What stands there many
    times is folded once."""
    written: set[str] = set()
    for text in texts:
        written.update(text.split())
    return set(words_of(" ".join(written)))


def snippet_of(haystack: str, wanted: list[str]) -> str | None:
    """
    An excerpt around the first of the `wanted` words that is in the text,
    marked **like this**; the beginning of the text if none is there letter by
    letter, as after a typo. None for an empty text.
    """
    folded = fold(haystack)
    for word in wanted:
        at = folded.find(fold(word))
        if at == -1:
            continue
        end = at + len(word)
        start, stop = max(0, at - _WINDOW), min(len(haystack), end + _WINDOW)
        return (
            f"{'…' if start else ''}{haystack[start:at]}**{haystack[at:end]}**"
            f"{haystack[end:stop]}{'…' if stop < len(haystack) else ''}"
        )
    excerpt = haystack.strip()
    if not excerpt:
        return None
    return excerpt[:_EXCERPT] + "…" if len(excerpt) > _EXCERPT else excerpt

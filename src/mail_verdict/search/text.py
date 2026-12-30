"""How text is compared: without case and accents, word by word, the way the
word index's own tokenizer does it. The index holds a word as it was written;
that ä, ö, ü and ß are also written ae, oe, ue and ss is known to the question
alone, which asks for each spelling (`spellings`)."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from functools import lru_cache
from typing import NamedTuple

_WORD = re.compile(r"[^\W_]+")
# After a, e and q the two letters ue are no ü, as in blaue, neue and Quelle.
_TWO_WAYS = re.compile(r"ae|oe|(?<![aeq])ue|ss|[äöüß]")
_OTHER_WAY = {
    "ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss", "ae": "a", "oe": "o", "ue": "u", "ss": "ß",
}
# A word with more places than three is asked for with the first three both ways.
_MOST_SPELLINGS = 8
_WINDOW = 60
_EXCERPT = 140


@lru_cache(maxsize=4096)
def _fold_char(char: str) -> str:
    """One character for one, so that places in the text stay the same."""
    return unicodedata.normalize("NFD", char)[0].lower()[:1] or char


def fold(text: str) -> str:
    """The text without case and accents, as long as it was."""
    return text.lower() if text.isascii() else "".join(map(_fold_char, text))


class Spelling(NamedTuple):
    """One way to write what was typed, folded."""

    text: str
    # Ends in the one letter that stands for the two typed last: as a beginning
    # it would find more than what was typed, "fa" for "fae".
    is_whole: bool = False


@lru_cache(maxsize=4096)
def spellings(typed: str) -> tuple[Spelling, ...]:
    """What was typed, folded, and its other spellings: Müller, Mueller and
    Strasse, Straße find each other."""
    typed = unicodedata.normalize("NFC", typed).lower()
    ways, at = [""], 0
    for place in _TWO_WAYS.finditer(typed):
        there, between = place[0], fold(typed[at:place.start()])
        same = fold(there)
        others = (same, _OTHER_WAY[there]) if len(ways) < _MOST_SPELLINGS else (same,)
        ways = [f"{way}{between}{other}" for way in ways for other in others]
        at = place.end()
    rest = fold(typed[at:])
    ending = typed[-2:] if at == len(typed) and typed[-2:] in ("ae", "oe", "ue") else ""
    return tuple(
        Spelling(way + rest, bool(ending) and not way.endswith(ending))
        for way in dict.fromkeys(ways)
    )


def place_of(typed: str, folded: str) -> tuple[int, int] | None:
    """Where in a folded text the first spelling of `typed` stands that is
    there: its start and end."""
    for spelling, is_whole in spellings(typed):
        at = folded.find(spelling)
        while is_whole and at != -1 and folded[at + len(spelling):][:1].isalnum():
            at = folded.find(spelling, at + 1)
        if at != -1:
            return at, at + len(spelling)
    return None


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
        if (place := place_of(word, folded)) is None:
            continue
        at, end = place
        start, stop = max(0, at - _WINDOW), min(len(haystack), end + _WINDOW)
        return (
            f"{'…' if start else ''}{haystack[start:at]}**{haystack[at:end]}**"
            f"{haystack[end:stop]}{'…' if stop < len(haystack) else ''}"
        )
    excerpt = haystack.strip()
    if not excerpt:
        return None
    return excerpt[:_EXCERPT] + "…" if len(excerpt) > _EXCERPT else excerpt

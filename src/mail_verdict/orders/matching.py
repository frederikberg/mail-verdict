"""
The orders list filter: whether an order's text holds what somebody typed.

It runs over the opened rows of one person, since the database holds them
sealed. A query is split into tokens, and every token has to appear in one of
the order's texts: literally, or -- close enough that a typo does not lose the
hit -- by trigram word similarity, measured the way pg_trgm's `%>` measures
it: the best similarity between the token's trigrams and those of any stretch
of the text.

An address (a token holding `@`) is matched literally only: two unrelated
addresses of one domain score higher than a genuine typo does.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

# Validated against real typos.
_SIMILARITY_THRESHOLD = 0.6
_WORD_RE = re.compile(r"[^\W_]+")
# Punctuation that belongs to a sentence, not to the token it touches.
_EDGE_PUNCTUATION = ".,;:!?()[]{}<>\"'`*"


def tokens(query: str) -> list[str]:
    """The distinct tokens of a query, lower-cased."""
    found: list[str] = []
    for chunk in query.lower().split():
        address = chunk.strip(_EDGE_PUNCTUATION)
        found.extend([address] if "@" in address else _WORD_RE.findall(chunk))
    return list(dict.fromkeys(found))


def _trigrams(text: str) -> list[str]:
    """The trigrams of every word of a text, in reading order; each word is
    padded with two spaces before and one after."""
    out: list[str] = []
    for word in _WORD_RE.findall(text):
        padded = f"  {word} "
        out.extend(padded[i : i + 3] for i in range(len(padded) - 2))
    return out


def _word_similarity(wanted: set[str], text: list[str]) -> float:
    """The highest similarity of `wanted` with the trigrams of a stretch of
    `text`. Only a stretch that starts and ends on a shared trigram can be the
    best one."""
    shared = [i for i, trigram in enumerate(text) if trigram in wanted]
    best = 0.0
    for n, start in enumerate(shared):
        seen: set[str] = set()
        hits = 0
        previous = start
        for end in shared[n:]:
            for trigram in text[previous : end + 1]:
                if trigram not in seen:
                    seen.add(trigram)
                    hits += trigram in wanted
            previous = end + 1
            best = max(best, hits / (len(wanted) + len(seen) - hits))
            if len(seen) - hits > len(wanted):
                break
    return best


def matches(wanted: Sequence[str], texts: Sequence[str | None]) -> bool:
    """Whether every token of `wanted` is found in one of `texts`."""
    lowered = [text.lower() for text in texts if text]
    split: list[list[str]] | None = None
    for token in wanted:
        if any(token in text for text in lowered):
            continue
        if "@" in token:
            return False
        if split is None:
            split = [_trigrams(text) for text in lowered]
        trigrams = set(_trigrams(token))
        if not any(_word_similarity(trigrams, text) >= _SIMILARITY_THRESHOLD for text in split):
            return False
    return True

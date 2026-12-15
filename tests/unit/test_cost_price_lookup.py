"""Which price a reported model name takes."""

from __future__ import annotations

from mail_verdict.config.loader import ModelPrice
from mail_verdict.usage.cost import price_for

_BASE = ModelPrice(input=2.0, output=10.0, cache_read=0.1, cache_write=2.5)
_MINI = ModelPrice(input=0.2, output=1.0, cache_read=0.01, cache_write=0.25)
_PRICES = {"gpt-x": _BASE, "gpt-x-mini": _MINI}


def test_a_dated_snapshot_takes_the_price_of_its_model() -> None:
    assert price_for("gpt-x-2026-11-03", _PRICES) is _BASE
    assert price_for("gpt-x-mini-20261103", _PRICES) is _MINI


def test_the_exact_name_wins() -> None:
    assert price_for("gpt-x-mini", _PRICES) is _MINI


def test_a_model_without_a_price_stays_unknown() -> None:
    assert price_for("gpt-y", _PRICES) is None
    assert price_for("gpt-y-2026-11-03", _PRICES) is None
    assert price_for("gpt-x-turbo", _PRICES) is None

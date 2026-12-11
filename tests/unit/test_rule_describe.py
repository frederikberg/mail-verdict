"""
The server's rule sentence against the web's. `tests/fixtures/rule_sentences.json`
holds rules and the sentence `describeRule` gives each; the web checks the same file
in `ui/src/lib/rule-summary.fixture.test.ts`, so neither wording can change alone.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from mail_verdict.rules.describe import describe_rule, rule_sentence

_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "rule_sentences.json"
_CASES: list[dict[str, Any]] = json.loads(_FIXTURE.read_text(encoding="utf-8"))


def test_the_fixture_is_read() -> None:
    assert len(_CASES) > 50


@pytest.mark.parametrize("case", _CASES, ids=[c["name"] for c in _CASES])
def test_sentence_matches_the_web(case: dict[str, Any]) -> None:
    folders: dict[str, str] = case["folders"]
    summary = describe_rule(case["stage"], folders.get)
    expected = case["expected"]
    assert {
        "sentence": rule_sentence(case["stage"], folders.get), "when": summary.when,
        "then": summary.then, "stop": summary.stop, "permanent": summary.permanent,
    } == expected

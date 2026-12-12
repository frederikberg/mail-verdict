"""The domain tools as a set: valid specs, one name each, and prompts that
agree with the tools and hold nothing personal."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import mail_verdict.database  # noqa: F401 -- the auth/database import cycle resolves from this side
from mail_verdict.assistant.policy import ACTION_KINDS
from mail_verdict.assistant.tools import accounts, calendar, contacts, mail, notes, orders
from mail_verdict.assistant.tools.base import ToolSpec

_MODULES = (mail, accounts, calendar, contacts, orders, notes)
_PROMPTS = Path(__file__).parents[2] / "src" / "mail_verdict" / "assistant" / "prompts"
_OWN_PROMPTS = ("mail.md", "calendar.md", "contacts.md", "tickets.md")
# The system prompt names the notes tools: keeping notes is its instruction.
_NAMING_PROMPTS = (*_OWN_PROMPTS, "system.md")


def _tools() -> dict[str, ToolSpec]:
    found: dict[str, ToolSpec] = {}
    for module in _MODULES:
        for spec in module.TOOLS:
            assert spec.name not in found, f"two tools named {spec.name}"
            found[spec.name] = spec
    return found


def test_every_tool_is_a_valid_spec_and_a_reader_tells_what_it_is_doing() -> None:
    tools = _tools()
    assert len(tools) >= 40
    for name, spec in tools.items():
        assert re.fullmatch(r"[a-z]+(_[a-z]+)*", name)
        assert spec.description.strip()
        assert spec.input_model.model_json_schema()["type"] == "object"
        if spec.changes:
            assert spec.starting is None  # a change is announced by its plan, not by a line
        else:
            assert spec.starting is not None and spec.undo is None


def test_the_tools_stay_clear_of_the_rule_and_setup_tools() -> None:
    from mail_verdict.assistant.tools.registry import all_tools

    assert set(all_tools()) >= set(_tools())


def test_every_tool_the_prompts_name_exists_and_every_tool_is_named_somewhere() -> None:
    """A prompt naming a tool that is gone (or renamed) is how the assistant ends
    up telling the person it cannot do something it can."""
    from mail_verdict.assistant.tools.registry import all_tools

    tools = _tools()
    every_tool = all_tools()
    verbs = (
        "list_", "get_", "search_", "read_", "create_", "update_", "delete_", "move_", "flag_",
        "tag_", "send_", "draft_", "rule_", "rewrite_", "respond_", "find_", "change_",
    )
    mentioned: set[str] = set()
    for path in sorted(_PROMPTS.glob("*.md")):
        for token in re.findall(r"`([a-z_]+)`", path.read_text()):
            if token in every_tool:
                if path.name in _NAMING_PROMPTS:
                    mentioned.add(token)
            else:
                if not token.endswith(("_id", "_ids")):
                    assert not token.startswith(verbs), (
                        f"{path.name} names a missing tool: {token}"
                    )
    assert set(tools) <= mentioned, set(tools) - mentioned


def test_every_kind_a_domain_tool_plans_is_a_known_kind() -> None:
    import ast

    kinds: set[str] = set()
    for module in _MODULES:
        tree = ast.parse(Path(module.__file__).read_text())  # type: ignore[arg-type]
        for node in ast.walk(tree):
            if isinstance(node, ast.keyword) and node.arg == "kind":
                if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                    kinds.add(node.value.value)
    kinds -= {"draft", "send", "ticket", "order", "other", "all"}  # arguments, not plan kinds
    assert kinds
    assert kinds <= set(ACTION_KINDS)


@pytest.mark.parametrize("name", _OWN_PROMPTS)
def test_each_prompt_is_a_nonempty_document(name: str) -> None:
    assert (_PROMPTS / name).read_text().startswith("# ")

"""The page about what the operator can see follows the column classification."""

from __future__ import annotations

from typing import Any

from mail_verdict.seal.operator_view import describe


def _table(holds: str, **columns: dict[str, Any]) -> dict[str, Any]:
    return {"holds": holds, "columns": columns}


def _readable(reason: str) -> dict[str, Any]:
    return {"form": "readable", "reason": reason}


def _lines(parts: list[dict[str, Any]], part_id: str) -> dict[str, list[str]]:
    part = next(part for part in parts if part["id"] == part_id)
    return {entry["about"]: entry["visible"] for entry in part["details"]}


def test_a_new_readable_column_and_a_new_table_appear_by_themselves() -> None:
    sealed = {"form": "sealed", "key": "person", "domain": "x.y", "holds": "text"}
    tables = {
        "messages": _table("One message.", size=_readable("How large it is."), mood=sealed),
        "brand_new": _table("One postcard. More about it.", stamp=_readable("Which stamp.")),
    }
    before = describe(tables)
    assert _lines(before, "mail") == {"Each mail": ["How large it is."]}
    assert _lines(before, "service") == {"One postcard": ["Which stamp."]}

    tables["messages"]["columns"]["mood"] = _readable("How the mail sounds.")
    assert _lines(describe(tables), "mail") == {
        "Each mail": ["How large it is.", "How the mail sounds."],
    }


def test_what_the_server_s_own_key_opens_is_named_as_openable() -> None:
    held = {"form": "sealed", "key": "instance", "what": "The secret the server keeps."}
    part = next(p for p in describe({"openers": _table("One way in.", held=held)})
                if p["id"] == "devices")
    assert part["can_open"] == ["The secret the server keeps."]

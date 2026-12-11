"""
One sentence per rule, as the Rules page shows it.

A port of `describeRule` and `summaryText` in `ui/src/lib/rule-summary.ts`,
for the clients that have no Rules page of their own. The two are pinned to
each other by `tests/fixtures/rule_sentences.json`, which both test suites
read: a change to either wording fails the other side until it follows.

The vocabulary is the closed set the server evaluates (`rules/conditions.py`
conditions, `pipeline/effect_codec.py` effects). A key this module does not
know is shown by its own name, never dropped. Values are formatted the way
JavaScript formats them, since the sentence must be identical.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx

# The rule's folder lookup: a folder id to its display name, None when unknown.
FolderNameLookup = Callable[[str], str | None]

CLASSIFY_SENTENCE = (
    "Reads every incoming mail with the administrator's model and decides whether it is spam"
)
ORDERS_SENTENCE = (
    "Bundles orders and tickets found in mail into the Orders list, for accounts with that "
    "switched on"
)

_MAX_WHEN_CHARS = 90
_SPECIAL_USE_LABEL = {
    "inbox": "Inbox", "junk": "Junk", "trash": "Trash", "archive": "Archive", "sent": "Sent",
    "drafts": "Drafts",
}


@dataclass(frozen=True)
class RuleSummary:
    """The pieces of a rule's sentence. `stop`: a matching mail ends the
    list for it. `permanent`: the rule removes mail from the server for
    good."""

    when: str
    then: str
    stop: bool
    permanent: bool


def rule_sentence(stage: Mapping[str, Any], folder_name: FolderNameLookup = lambda _: None) -> str:
    """The rule as one line, the way the Rules page words it for filtering
    and accessible names: the condition, an arrow, what happens."""
    summary = describe_rule(stage, folder_name)
    return f"{summary.when} → {summary.then}" if summary.then else summary.when


def describe_rule(
    stage: Mapping[str, Any], folder_name: FolderNameLookup = lambda _: None,
) -> RuleSummary:
    """A stage of the pipeline document as `when`, `then`, `stop` and
    `permanent`."""
    halt = bool(stage.get("halt"))
    stage_type = stage.get("type")
    if stage_type == "classify":
        return RuleSummary(CLASSIFY_SENTENCE, "", halt, False)
    if stage_type == "orders":
        return RuleSummary(ORDERS_SENTENCE, "", halt, False)
    if stage_type != "match":
        return RuleSummary(f"A “{_js_str(stage_type)}” step", "", halt, False)
    effects = _effects_of(stage)
    parts = [part for effect in effects for part in _describe_effect(effect, folder_name)]
    return RuleSummary(
        when=_describe_when((stage.get("config") or {}).get("when")),
        then=", ".join(parts) if parts else "do nothing",
        stop=halt,
        permanent=any(_is_object(e) and "expunge" in e for e in effects),
    )


def _effects_of(stage: Mapping[str, Any]) -> list[Any]:
    config = stage.get("config")
    effects = config.get("effects") if isinstance(config, dict) else None
    return effects if isinstance(effects, list) else []


# --- JavaScript formatting -----------------------------------------------------


def _is_object(value: Any) -> bool:
    return isinstance(value, dict)


def _utf16_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _js_number(value: float) -> str:
    if value == int(value) and abs(value) < 1e21:
        return str(int(value))
    return repr(value)


# What a browser's URL parser strips from both ends of a URL before parsing it.
_URL_EDGE = "".join(chr(c) for c in range(0x21))


def webhook_host(url: Any) -> str | None:
    """The host a webhook URL sends to, the way a browser's URL parser names
    it (an international name in its ASCII form, an IPv6 address in
    brackets); None when the URL names no host."""
    if not isinstance(url, str):
        return None
    try:
        host = httpx.URL(url.strip(_URL_EDGE)).raw_host.decode("ascii")
    except (httpx.InvalidURL, UnicodeDecodeError):
        return None
    if not host:
        return None
    return f"[{host}]" if ":" in host else host


def _js_str(value: Any) -> str:
    """JavaScript's `String(value)`."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return _js_number(value)
    if isinstance(value, list):
        return ",".join("" if v is None else _js_str(v) for v in value)
    if isinstance(value, dict):
        return "[object Object]"
    return str(value)


def _js_json(value: Any) -> str:
    """JavaScript's `JSON.stringify(value)`."""
    def plain(v: Any) -> Any:
        if isinstance(v, float) and v == int(v):
            return int(v)
        if isinstance(v, list):
            return [plain(x) for x in v]
        if isinstance(v, dict):
            return {k: plain(x) for k, x in v.items()}
        return v

    return json.dumps(plain(value), ensure_ascii=False, separators=(",", ":"))


def _js_to_number(value: Any) -> float:
    """JavaScript's `Number(value)`."""
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return 0.0
        try:
            return float(text)
        except ValueError:
            return math.nan
    return math.nan


def _format_bytes(value: Any) -> str:
    size = _js_to_number(value)
    if size >= 1024 * 1024:
        mb = size / (1024 * 1024)
        return f"{_js_number(mb) if mb == int(mb) else f'{mb:.1f}'} MB"
    if size >= 1024:
        return f"{math.floor(size / 1024 + 0.5)} KB"
    return f"{_js_number(size) if not math.isnan(size) else 'NaN'} B"


# --- Conditions ------------------------------------------------------------------


def _leaf_condition(key: str, value: Any) -> str:
    text = value if isinstance(value, str) else _js_json(value)
    match key:
        case "sender_match":
            return f"sender is {text}" if "@" in text else f"sender domain {text}"
        case "sender_domain":
            return f"sender domain {text}"
        case "subject_contains":
            return f"subject contains {text}"
        case "subject_matches":
            return f"subject matches /{text}/"
        case "body_contains":
            return f"body contains {text}"
        case "body_matches":
            return f"body matches /{text}/"
        case "header_match":
            field = _js_str(value.get("field", "")) if _is_object(value) else ""
            pattern = _js_str(value.get("pattern", "")) if _is_object(value) else ""
            return f"header {field} matches /{pattern}/"
        case "header_exists":
            return f"header {text} exists"
        case "size_gt":
            return f"larger than {_format_bytes(value)}"
        case "size_lt":
            return f"smaller than {_format_bytes(value)}"
        case "has_attachment":
            if isinstance(value, str) and value:
                return f"has a {value} attachment"
            return "has an attachment"
        case "folder_is":
            return f"in {text}"
        case "tag_is":
            return f"tagged {text}"
        case "verdict_is":
            return f"classified as {'spam' if value == 'spam' else 'not spam'}"
        case _:
            return key


def _leaf_count(cond: Any) -> int:
    if not _is_object(cond):
        return 0
    if isinstance(cond.get("all"), list):
        return sum(_leaf_count(c) for c in cond["all"])
    if isinstance(cond.get("any"), list):
        return sum(_leaf_count(c) for c in cond["any"])
    if "not" in cond:
        return _leaf_count(cond["not"])
    return 0 if not cond else 1


def _describe_condition(cond: Any) -> str:
    if not _is_object(cond) or not cond:
        return "every mail"
    if isinstance(cond.get("all"), list):
        if not cond["all"]:
            return "every mail"
        return " and ".join(_describe_condition(c) for c in cond["all"])
    if isinstance(cond.get("any"), list):
        items = [_describe_condition(c) for c in cond["any"]]
        shown = items[:2]
        rest = len(items) - len(shown)
        return f"any of: {', '.join(shown)}" + (f" (+{rest})" if rest > 0 else "")
    if "not" in cond:
        return f"not {_describe_condition(cond['not'])}"
    key = next(iter(cond))
    return _leaf_condition(key, cond[key])


def _describe_when(cond: Any) -> str:
    """The condition sentence, collapsed to a count when it would not fit a line."""
    text = _describe_condition(cond)
    if _utf16_length(text) <= _MAX_WHEN_CHARS:
        return text
    count = _leaf_count(cond)
    any_top = _is_object(cond) and isinstance(cond.get("any"), list)
    return f"any of {count} conditions" if any_top else f"{count} conditions"


# --- Effects ---------------------------------------------------------------------


def _describe_move(value: Mapping[str, Any], folder_name: FolderNameLookup) -> str:
    folder_id = value.get("folder_id")
    named = folder_name(folder_id) if isinstance(folder_id, str) else None
    given = value.get("folder_name")
    use = value.get("special_use")
    name = named
    if name is None and isinstance(given, str) and given:
        name = given
    if name is None and isinstance(use, str):
        name = _SPECIAL_USE_LABEL.get(use, use)
    return f"move to {name}" if name else "move to a folder"


def _describe_effect(effect: Any, folder_name: FolderNameLookup) -> list[str]:
    if not _is_object(effect) or not effect:
        return []
    kind = next(iter(effect))
    raw = effect[kind]
    value: Mapping[str, Any] = raw if _is_object(raw) else {}
    match kind:
        case "move":
            return [_describe_move(value, folder_name)]
        case "trash":
            return ["move to trash"]
        case "expunge":
            return ["delete permanently"]
        case "set_flags":
            out: list[str] = []
            if value.get("seen") is True:
                out.append("mark read")
            if value.get("seen") is False:
                out.append("mark unread")
            if value.get("flagged") is True:
                out.append("star")
            if value.get("flagged") is False:
                out.append("remove star")
            if value.get("answered") is True:
                out.append("mark answered")
            if value.get("deleted") is True:
                out.append("flag as deleted")
            return out
        case "keywords" | "tag":
            noun = "tag" if kind == "tag" else "keyword"
            add = value.get("add")
            remove = value.get("remove")
            return [
                *(f"add {noun} {_js_str(x)}" for x in (add if isinstance(add, list) else [])),
                *(
                    f"remove {noun} {_js_str(x)}"
                    for x in (remove if isinstance(remove, list) else [])
                ),
            ]
        case "notify":
            return ["notify"]
        case "webhook":
            name = value.get("name")
            host = webhook_host(value.get("url"))
            return [
                f"send to {_js_str(name) if name is not None else 'a webhook'}"
                + (f" at {host}" if host else "")
            ]
        case "record_verdict":
            return ["record verdict"]
        case "enqueue_order":
            return ["queue for orders"]
        case _:
            return [kind]

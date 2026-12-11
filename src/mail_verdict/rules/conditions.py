"""
Rule condition evaluation.

Composable conditions with all/any/not operators.
Each condition type implements a simple predicate against mail context.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class MailContext:
    """
    Unified mail context passed to condition evaluators.

    Aggregates mail data from DB model, IMAP state, and enrichment results.
    """

    mail_id: Any | None = None
    subject: str = ""
    body_text: str = ""
    body_html: str = ""
    from_addr: str = ""
    to_addrs: list[str] = field(default_factory=list)
    cc_addrs: list[str] = field(default_factory=list)
    raw_headers: dict[str, Any] = field(default_factory=dict)
    size_bytes: int = 0
    has_attachments: bool = False
    attachment_types: list[str] = field(default_factory=list)
    folder: str = ""
    tags: list[str] = field(default_factory=list)
    # None means "no verdict yet" -- distinct from either boolean outcome,
    # so a verdict_is condition can require a spam/not-spam verdict to
    # exist rather than treating an unclassified message as not-spam.
    verdict_is_spam: bool | None = None


class ConditionEvaluator:
    """
    Evaluates a single condition dict against a MailContext.

    Condition types:
        - subject_contains / body_contains (substring, case-insensitive)
        - subject_matches / body_matches (regex)
        - sender_match (address or domain)
        - sender_domain (domain only)
        - header_match(field, pattern) -- field matched case-insensitively
        - header_exists(field) -- field matched case-insensitively
        - size_gt / size_lt (bytes)
        - has_attachment (bool, optional type filter)
        - folder_is(name)
        - tag_is(tag_name)
        - verdict_is("spam" | "not-spam") -- the current verdict for this
          message, however it was produced; never true for a message with
          no verdict yet
    """

    _EVALUATORS: dict[str, str] = {
        "subject_contains": "_eval_subject_contains",
        "body_contains": "_eval_body_contains",
        "subject_matches": "_eval_subject_matches",
        "body_matches": "_eval_body_matches",
        "sender_match": "_eval_sender_match",
        "sender_domain": "_eval_sender_domain",
        "header_match": "_eval_header_match",
        "header_exists": "_eval_header_exists",
        "size_gt": "_eval_size_gt",
        "size_lt": "_eval_size_lt",
        "has_attachment": "_eval_has_attachment",
        "folder_is": "_eval_folder_is",
        "tag_is": "_eval_tag_is",
        "verdict_is": "_eval_verdict_is",
    }

    KNOWN_TYPES: frozenset[str] = frozenset(_EVALUATORS)

    def evaluate(self, condition: dict[str, Any], ctx: MailContext) -> bool:
        """
        Evaluate a single condition against mail context.

        A leaf condition dict must carry exactly one key.
        document_validation.py rejects more than one at write time --
        `{"subject_contains": "x", "sender_domain": "y"}` reads as AND to
        anyone looking at it, and iterating the dict while returning on
        the first key silently evaluated only "x" and ignored "y" rather
        than raising. Getting here with more than one key means a caller
        is evaluating a tree that bypassed that validation (an unsaved
        edit under test, most likely), so it is raised rather than
        repeated: a wrong-but-silent answer is worse than a loud one.

        Args:
            condition: Condition dict (e.g. {"subject_contains": "invoice"})
            ctx: Mail context to evaluate against

        Returns:
            True if condition matches

        Raises:
            ValueError: `condition` has more than one key
        """
        if len(condition) > 1:
            raise ValueError(
                f"a leaf condition may only have one key, got {sorted(condition)!r} -- "
                "use 'all' to combine conditions"
            )
        for key, value in condition.items():
            method_name = self._EVALUATORS.get(key)
            if method_name is None:
                logger.warning("Unknown condition type", extra={"type": key})
                return False
            method = getattr(self, method_name)
            return bool(method(value, ctx))
        return False

    def _eval_subject_contains(self, value: str, ctx: MailContext) -> bool:
        """Case-insensitive substring match on subject."""
        return value.lower() in ctx.subject.lower()

    def _eval_body_contains(self, value: str, ctx: MailContext) -> bool:
        """Case-insensitive substring match on body text."""
        return value.lower() in ctx.body_text.lower()

    def _eval_subject_matches(self, pattern: str, ctx: MailContext) -> bool:
        """Regex match on subject."""
        try:
            return bool(re.search(pattern, ctx.subject, re.IGNORECASE))
        except re.error:
            logger.warning("Invalid regex pattern", extra={"pattern": pattern})
            return False

    def _eval_body_matches(self, pattern: str, ctx: MailContext) -> bool:
        """Regex match on body text."""
        try:
            return bool(re.search(pattern, ctx.body_text, re.IGNORECASE))
        except re.error:
            logger.warning("Invalid regex pattern", extra={"pattern": pattern})
            return False

    def _eval_sender_match(self, value: str, ctx: MailContext) -> bool:
        """Match sender address or domain."""
        from_lower = ctx.from_addr.lower()
        value_lower = value.lower()
        if "@" in value_lower:
            return from_lower == value_lower
        return from_lower.endswith(f"@{value_lower}")

    def _eval_sender_domain(self, value: str, ctx: MailContext) -> bool:
        """Match sender domain only."""
        from_lower = ctx.from_addr.lower()
        return from_lower.endswith(f"@{value.lower()}")

    def _eval_header_match(self, value: dict[str, str], ctx: MailContext) -> bool:
        """Match a specific header field against a regex pattern.

        The field name is matched case-insensitively -- raw_headers is
        always lower-cased at the source (message_view.py's own load), so
        a rule naming "From" would otherwise silently match nothing
        against a header dict that only ever holds "from"."""
        header_field = str(value.get("field", "")).lower()
        pattern = value.get("pattern", "")
        header_value = str(ctx.raw_headers.get(header_field, ""))
        try:
            return bool(re.search(pattern, header_value, re.IGNORECASE))
        except re.error:
            logger.warning("Invalid regex pattern", extra={"pattern": pattern})
            return False

    def _eval_header_exists(self, value: str, ctx: MailContext) -> bool:
        """Check if a header field exists -- field name matched
        case-insensitively, the same reason _eval_header_match is."""
        return str(value).lower() in ctx.raw_headers

    def _eval_size_gt(self, value: int, ctx: MailContext) -> bool:
        """Check if mail size exceeds threshold in bytes."""
        return ctx.size_bytes > value

    def _eval_size_lt(self, value: int, ctx: MailContext) -> bool:
        """Check if mail size is below threshold in bytes."""
        return ctx.size_bytes < value

    def _eval_has_attachment(self, value: Any, ctx: MailContext) -> bool:
        """Check for attachments, optionally filtering by MIME type."""
        if isinstance(value, str):
            return any(value.lower() in t.lower() for t in ctx.attachment_types)
        return ctx.has_attachments

    def _eval_folder_is(self, value: str, ctx: MailContext) -> bool:
        """Check current folder name."""
        return ctx.folder.lower() == value.lower()

    def _eval_tag_is(self, value: str, ctx: MailContext) -> bool:
        """Check if mail has a specific tag (from Postgres)."""
        return value.lower() in [t.lower() for t in ctx.tags]

    def _eval_verdict_is(self, value: str, ctx: MailContext) -> bool:
        """Check the current verdict against "spam" or "not-spam". A
        message with no verdict yet never matches either value."""
        if ctx.verdict_is_spam is None:
            return False
        return ctx.verdict_is_spam == (value == "spam")


# The closed vocabulary a condition leaf key must belong to -- exposed at
# module level so a document's `when` tree can be validated statically at
# write time (pipeline/document_validation.py), without constructing an
# evaluator or a MailContext just to ask what it knows.
KNOWN_CONDITION_TYPES: frozenset[str] = ConditionEvaluator.KNOWN_TYPES

# The keys that make a condition object a composite; such an object carries
# exactly that one key.
COMPOSITE_CONDITION_KEYS: frozenset[str] = frozenset({"all", "any", "not"})

# One line per condition type: the shape of its value, then what it
# means, separated by " -- ". Rendered into the assistant's rule tool
# description (assistant/tools/rules.py), so a model sees the vocabulary
# exactly as the evaluators implement it; a test requires an entry for every
# type.
CONDITION_SYNTAX: dict[str, str] = {
    "subject_contains": '"text" -- substring of the subject, case-insensitive',
    "body_contains": '"text" -- substring of the body text, case-insensitive',
    "subject_matches": '"regex" -- regular expression searched in the subject, case-insensitive',
    "body_matches": '"regex" -- regular expression searched in the body text, case-insensitive',
    "sender_match": (
        '"user@example.com" or "example.com" -- the exact sender address, or any sender '
        "at that domain"
    ),
    "sender_domain": '"example.com" -- any sender at exactly that domain',
    "header_match": (
        '{"field": "from", "pattern": "regex"} -- regex searched in one raw header, '
        "display name included"
    ),
    "header_exists": '"x-mailer" -- the header is present',
    "size_gt": "<integer bytes> -- the mail is larger than this",
    "size_lt": "<integer bytes> -- the mail is smaller than this",
    "has_attachment": 'true, or "pdf" -- an attachment whose type contains that text',
    "folder_is": '"INBOX" -- the folder the mail is in',
    "tag_is": '"name" -- the mail carries that tag',
    "verdict_is": '"spam" or "not-spam" -- the spam verdict; never true for unclassified mail',
}


def render_condition_syntax() -> str:
    """CONDITION_SYNTAX as one bullet per type, `- {"key": <shape>} -- meaning`."""
    lines = []
    for key, text in CONDITION_SYNTAX.items():
        shape, _, meaning = text.partition(" -- ")
        lines.append(f'- {{"{key}": {shape}}} -- {meaning}')
    return "\n".join(lines)


def evaluate_condition(
    condition: dict[str, Any],
    ctx: MailContext,
    evaluator: ConditionEvaluator | None = None,
) -> bool:
    """
    Evaluate a condition or composite condition against mail context.

    Supports composition:
        - all: [...] (AND)
        - any: [...] (OR)
        - not: {...} (negate)
        - Single condition shorthand (just the condition dict)

    Args:
        condition: Condition dict, possibly with all/any/not composition
        ctx: Mail context
        evaluator: Optional evaluator instance (creates one if not provided)

    Returns:
        True if condition matches

    Raises:
        ValueError: a condition object carries more than one key
    """
    if evaluator is None:
        evaluator = ConditionEvaluator()

    # A composite key next to any other key would silently win; the
    # leaf evaluator already raises for the same shape.
    if len(condition) > 1 and COMPOSITE_CONDITION_KEYS & condition.keys():
        raise ValueError(
            f"a condition may only have one key, got {sorted(condition)!r} -- "
            "use 'all' to combine conditions"
        )

    # Composite: all (AND)
    if "all" in condition:
        return all(evaluate_condition(c, ctx, evaluator) for c in condition["all"])

    # Composite: any (OR)
    if "any" in condition:
        return any(evaluate_condition(c, ctx, evaluator) for c in condition["any"])

    # Composite: not (negate)
    if "not" in condition:
        return not evaluate_condition(condition["not"], ctx, evaluator)

    # Single condition
    return evaluator.evaluate(condition, ctx)

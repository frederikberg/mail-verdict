"""
The `match` stage: today's rule, generalised. A condition tree evaluated
against the message and its current verdict; on a match, the configured
effects are returned for the runner to apply.

Carries `rules/conditions.py`'s condition tree unchanged, plus
`verdict_is` -- see that module for the full set of condition types.
"""

from __future__ import annotations

import builtins
from typing import Any, ClassVar

from pydantic import BaseModel, Field

from mail_verdict.pipeline.context import RunContext, VerdictView
from mail_verdict.pipeline.contracts import StageOutcome
from mail_verdict.pipeline.effect_codec import parse_effect
from mail_verdict.pipeline.message_view import MessageView, extract_display_name_and_addr
from mail_verdict.rules.conditions import MailContext, evaluate_condition


class MatchConfig(BaseModel):
    """Configuration for a `match` stage."""

    when: dict[str, Any] = Field(default_factory=dict)
    effects: list[dict[str, Any]] = Field(default_factory=list)


class MatchStage:
    """A condition tree with effects to apply when it matches."""

    type: ClassVar[str] = "match"
    runs_on: ClassVar[frozenset[str]] = frozenset({"live", "historical"})

    @classmethod
    def config_schema(cls) -> builtins.type[BaseModel]:
        return MatchConfig

    def __init__(self, stage_id: str, config: MatchConfig) -> None:
        self._stage_id = stage_id
        self._config = config
        # Parsed once at construction, not per execute() -- a stage is
        # rebuilt whenever the pipeline definition changes (see
        # pipeline/revisions.py), so this still tracks edits.
        self._effects = tuple(parse_effect(e) for e in config.effects)

    async def execute(self, msg: MessageView, ctx: RunContext) -> StageOutcome:
        matched = matches_message(self._config.when, msg, ctx.verdict)
        if not matched:
            return StageOutcome(matched=False, detail="conditions did not match")
        if ctx.catching_up and matches_message(self._config.when, msg, None):
            return StageOutcome(matched=True, detail="applied when the mail arrived")
        return StageOutcome(
            matched=True, effects=self._effects,
            detail=f"matched, {len(self._effects)} effect(s)",
        )


def matches_message(when: dict[str, Any], msg: MessageView, verdict: VerdictView | None) -> bool:
    """Whether a `match` stage's condition tree holds for one message --
    the same evaluation `execute` makes, for a caller (the webhook
    backfill) that has no run in flight. An empty tree always matches."""
    return evaluate_condition(when, _mail_context(msg, verdict)) if when else True


def _to_mail_context(msg: MessageView, ctx: RunContext) -> MailContext:
    return _mail_context(msg, ctx.verdict)


def _mail_context(msg: MessageView, verdict: VerdictView | None) -> MailContext:
    # msg.from_addr is the raw From header -- display name and all, e.g.
    # '"Acme Billing" <invoice+statements@mail.acme-billing.example>'. sender_match
    # and sender_domain compare against a bare address, so a display name
    # would make an exact match impossible and a domain suffix check fail
    # even when the address is exactly right. A bare-address From (no
    # display name) parses to itself unchanged.
    _, bare_from_addr = extract_display_name_and_addr(msg.from_addr)
    return MailContext(
        mail_id=msg.message_id,
        subject=msg.subject,
        body_text=msg.body,
        body_html="",
        from_addr=bare_from_addr,
        to_addrs=list(msg.to_addrs),
        cc_addrs=list(msg.cc_addrs),
        raw_headers=dict(msg.headers),
        size_bytes=msg.size_bytes,
        has_attachments=msg.has_attachments,
        attachment_types=list(msg.attachment_types),
        folder=msg.folder.imap_name,
        tags=list(msg.tags),
        verdict_is_spam=verdict.is_spam if verdict is not None else None,
    )

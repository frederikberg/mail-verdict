"""
Rules: read them, propose a change to them.

`propose_rule_change` never changes anything by itself. Its plan is a
`rule_proposal` card (rules/proposals.py works out the sentences, the test
against the newest mails and the warnings), the kind `rules.change` always
waits for the person, and only an accepted proposal reaches `run`, which
stores the very rule list the card showed -- as a new revision of the
person's document, refused when the rules changed since the proposal.

The plan's `card` carries the item fields the tool owns: `title`, `rules`,
`accounts` and `test`. Its `warnings` are the plan's.

A proposal the person could not have written by hand (a document that does
not validate, a folder that does not exist, an effect only an admin may
write) raises `RuleProposalRefused` from `plan`: the model is told why and
proposes again; no card is drawn.
"""

from __future__ import annotations

import copy
import json
import uuid
from dataclasses import replace
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import select

from mail_verdict.api.assistant_schemas import Chip
from mail_verdict.assistant.tools.base import (
    Plan,
    PlannedChange,
    ReceiptDraft,
    ToolContext,
    ToolResult,
    ToolSpec,
)
from mail_verdict.auth.ownership import account_display_name
from mail_verdict.core.folder_names import folder_display_name, name_columns
from mail_verdict.database.models import AssistantChat, Folder, FolderPrefs
from mail_verdict.database.repository import AccountRepository
from mail_verdict.pipeline.context import current_verdict_for_mail
from mail_verdict.pipeline.document_validation import DocumentValidationError, validate_document
from mail_verdict.pipeline.effect_codec import render_effect_syntax
from mail_verdict.pipeline.message_view import MessageView, load_message_view
from mail_verdict.pipeline.revisions import (
    PipelineRevisionRepository,
    StaleRevisionError,
    definition_to_document,
)
from mail_verdict.pipeline.template import current_or_template
from mail_verdict.rules.conditions import render_condition_syntax
from mail_verdict.rules.proposals import (
    LoadControl,
    Proposal,
    RuleChange,
    RuleEdit,
    RuleScene,
    build_proposal,
    done_sentence,
    load_control,
    rule_changes,
    rule_chip,
    sentence_of,
)

_VERB = {"added": "Add", "changed": "Change", "moved": "Move", "removed": "Remove"}


class ListRulesArgs(BaseModel):
    """No arguments."""


class ProposeRuleChangeArgs(BaseModel):
    """The edits that make up one proposal."""

    edits: list[RuleEdit] = Field(min_length=1)


_PROPOSE_DESCRIPTION = f"""\
Propose a change to the person's mail rules: add, change, move or remove one or more rules in
one proposal. Nothing is saved: the person sees each rule as a sentence, before and after, a
test against their last 100 mails and any warnings, and the rules exist only after they accept.
Read the current rules with list_rules first, and look at similar mail so the condition fits.

A rule runs on each incoming mail whose condition holds, and applies its effects; with `halt`
true no later rule is applied to that mail. Every effect a rule written by hand may carry is
allowed, including permanent deletion, a notification and (for an administrator) a webhook:
the person is warned about these on the proposal, so propose what they asked for and name
those effects in your own words too.

Edits: `add` needs name, when, effects and accounts (a list of account ids, or "all"); it
goes at the end unless `position` or `after_stage_id` says otherwise. `update` names a rule
by `stage_id` and carries only what changes. `remove` needs just the `stage_id`. A proposal
that a hand-written rule list could not be (an unknown condition, a folder that does not
exist) is refused with the reason: correct it and propose again.

Conditions (`when`), one key per object, combined with all/any/not:
{render_condition_syntax()}

Effects (`effects`), a list of one-key objects:
{render_effect_syntax()}
"""


# --- The scene ---------------------------------------------------------------------


async def _origin(ctx: ToolContext) -> tuple[MessageView | None, Any]:
    """The mail the chat was opened on -- "Add rule", or a chat about the
    mail with any other wish -- when it is still the person's own."""
    async with ctx.db.session() as session:
        starter = (
            await session.execute(
                select(AssistantChat.starter).where(
                    AssistantChat.id == ctx.chat_id,
                    AssistantChat.user_id == ctx.scope.require_user(),
                )
            )
        ).scalar_one_or_none()
        raw = (starter or {}).get("message_id")
        view = await load_message_view(session, uuid.UUID(raw)) if raw else None
    if view is None or not ctx.scope.owns_account(view.account_id):
        return None, None
    return view, await current_verdict_for_mail(ctx.db, view.message_id)


async def _load_scene(ctx: ToolContext) -> RuleScene:
    definition = await current_or_template(
        PipelineRevisionRepository(ctx.db), ctx.scope.require_user(),
    )
    accounts = {
        str(a.id): account_display_name(a.name)
        for a in await AccountRepository(ctx.db).get_all() if ctx.scope.owns_account(a.id)
    }
    async with ctx.db.session() as session:
        rows = (
            await session.execute(
                select(Folder.id, Folder.account_id, Folder.imap_name, *name_columns())
                .outerjoin(FolderPrefs, FolderPrefs.folder_id == Folder.id)
                .where(
                    Folder.account_id.in_([uuid.UUID(a) for a in accounts]),
                    Folder.deleted_at.is_(None),
                )
            )
        ).all()
    folder_names: dict[str, list[str]] = {a: [] for a in accounts}
    for row in rows:
        folder_names[str(row.account_id)].append(row.imap_name)
    origin, verdict = await _origin(ctx)
    return RuleScene(
        # The one place the owner's real role matters: which effects they may write by hand.
        author=replace(ctx.scope, is_admin=ctx.owner_is_admin),
        stages=copy.deepcopy(definition_to_document(definition)["stages"]),  # type: ignore[arg-type]
        enabled=definition.enabled, revision=definition.revision, accounts=accounts,
        folders={
            str(r.id): folder_display_name(r.shown_name, r.role, r.imap_name, r.own_name)
            for r in rows
        },
        folder_names=folder_names, origin=origin, origin_verdict=verdict,
    )


def _control_loader(ctx: ToolContext) -> LoadControl:
    async def load(account_ids: Any) -> list[MessageView]:
        async with ctx.db.session() as session:
            return await load_control(session, account_ids)

    return load


# --- list_rules ----------------------------------------------------------------------


async def _list_rules(
    ctx: ToolContext, args: ListRulesArgs, guard: dict[str, Any] | None,
) -> ToolResult:
    scene = await _load_scene(ctx)
    rules = [
        {
            "stage_id": s["stage_id"], "name": s["name"], "enabled": s["enabled"],
            "halt": s["halt"], "accounts": s["accounts"], "when": s["config"].get("when"),
            "effects": s["config"].get("effects"), "sentence": sentence_of(scene, s),
        }
        for s in scene.stages if s["type"] == "match"
    ]
    others = [
        {"stage_id": s["stage_id"], "type": s["type"], "name": s["name"]}
        for s in scene.stages if s["type"] != "match"
    ]
    content = {
        "revision": scene.revision, "enabled": scene.enabled,
        "accounts": [{"id": i, "name": n} for i, n in scene.accounts.items()],
        "folders_by_account": scene.folder_names,
        "rules_in_order": rules, "other_steps_in_order": others,
    }
    return ToolResult(
        content=json.dumps(content, ensure_ascii=False),
        sentence="Looked at your rules",
        chips=[rule_chip(scene, s) for s in scene.stages if s["type"] == "match"][:50],
    )


# --- propose_rule_change -----------------------------------------------------------


def _planned(scene: RuleScene, change: RuleChange) -> PlannedChange:
    stage = change.after or change.before
    assert stage is not None
    return PlannedChange(
        sentence=f'{_VERB[change.kind]} rule "{change.name}"',
        chips=[rule_chip(scene, stage, missing=change.kind == "removed")],
    )


def _guard_of(proposal: Proposal) -> dict[str, Any]:
    return {
        "base_revision": proposal.base_revision, "enabled": proposal.enabled,
        "stages": proposal.stages,
    }


async def _plan_proposal(ctx: ToolContext, args: ProposeRuleChangeArgs) -> Plan:
    scene = await _load_scene(ctx)
    proposal = await build_proposal(ctx.db, scene, args.edits, _control_loader(ctx))
    return Plan(
        kind="rules.change",
        changes=[_planned(scene, c) for c in proposal.changes],
        warnings=proposal.warnings,
        card={
            "title": proposal.title,
            "rules": [r.model_dump(mode="json") for r in proposal.rules],
            "accounts": [a.model_dump(mode="json") for a in proposal.accounts],
            "test": proposal.test.model_dump(mode="json") if proposal.test else None,
        },
        guard=_guard_of(proposal),
    )


async def _announce(ctx: ToolContext) -> None:
    # The pipeline routes' own announcement, so every open Rules page follows.
    from mail_verdict.api.pipeline import _announce_pipeline_changed

    await _announce_pipeline_changed(ctx.scope)


async def _accept_proposal(
    ctx: ToolContext, args: ProposeRuleChangeArgs, guard: dict[str, Any] | None,
) -> ToolResult:
    scene = await _load_scene(ctx)
    if guard is None:
        guard = _guard_of(await build_proposal(ctx.db, scene, args.edits, _control_loader(ctx)))
    if scene.revision != guard["base_revision"]:
        return ToolResult(
            content=(
                f"Nothing was saved: the person's rules changed since this was proposed "
                f"(revision {guard['base_revision']}, now {scene.revision}). Read them again "
                "with list_rules and propose again."
            ),
            is_error=True,
            stale=True,
        )

    document = {"enabled": guard["enabled"], "stages": guard["stages"]}
    try:
        validate_document(document, scope=scene.author)
    except DocumentValidationError as exc:
        return ToolResult(content=f"Nothing was saved: {'; '.join(exc.problems)}", is_error=True)

    before = {"enabled": scene.enabled, "stages": scene.stages}
    changes = rule_changes(scene.stages, guard["stages"])
    try:
        revision = await PipelineRevisionRepository(ctx.db).append(
            ctx.scope.require_user(), document, note="assistant: " + done_sentence(changes),
            expected_base_revision=guard["base_revision"],
        )
    except StaleRevisionError:
        return ToolResult(
            content=(
                "Nothing was saved: the person's rules changed just now. Read them again with "
                "list_rules and propose again."
            ),
            is_error=True,
            stale=True,
        )
    await _announce(ctx)

    chips: list[Chip] = [
        rule_chip(scene, c.after or c.before or {}, missing=c.kind == "removed") for c in changes
    ]
    return ToolResult(
        content=f"Saved. {done_sentence(changes)}. The rules are now at revision {revision}.",
        receipts=[ReceiptDraft(
            sentence=done_sentence(changes), icon="rule", chips=chips[:50],
            undo={"revision": revision, "document": before},
        )],
    )


async def _undo_proposal(ctx: ToolContext, undo: dict[str, Any]) -> bool:
    """Put the rules back as they were, only while nothing has been saved
    since."""
    try:
        await PipelineRevisionRepository(ctx.db).append(
            ctx.scope.require_user(), undo["document"], note="assistant: change undone",
            expected_base_revision=undo["revision"],
        )
    except StaleRevisionError:
        return False
    await _announce(ctx)
    return True


TOOLS: list[ToolSpec] = [
    ToolSpec(
        name="list_rules",
        description=(
            "The person's rules in the order they run, each with its condition, effects and "
            "a sentence, plus the pipeline's other fixed steps, their accounts and each "
            "account's folders. Read it before proposing a change."
        ),
        input_model=ListRulesArgs, run=_list_rules, starting=lambda _args: "Reading your rules",
        own_data=True,
    ),
    ToolSpec(
        name="propose_rule_change",
        description=_PROPOSE_DESCRIPTION,
        input_model=ProposeRuleChangeArgs, run=_accept_proposal, plan=_plan_proposal,
        undo=_undo_proposal,
    ),
]

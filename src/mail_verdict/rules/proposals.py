"""
A proposed change to a person's rules, worked out without storing anything.

A rule is a `match` stage of the pipeline document. A proposal is a list of
edits (add, update or remove a rule, optionally at a new place in the list)
applied to the current stage list. The result is checked, measured and
described:

- **Refused**, as a hand-written rule would be: anything `validate_document`
  rejects (shape, unknown vocabulary, foreign accounts, a webhook of somebody
  who is not an admin to an internal address) and a target folder that does not exist. The reason is
  written for the model, which proposes again.
- **Warned about**, never refused: permanent deletion, a webhook, a
  notification, the pipeline's own bookkeeping effects, a rule that would have
  caught a large share of the newest mails, a rule an earlier one makes
  unreachable for the mail the chat started from, and a change that does not
  touch that mail at all. The warnings are computed here from the rules and
  the mail, and the text is what the person reads.
- **Tested** against the newest `CONTROL_SIZE` mails of the accounts the
  touched rules apply to: how many they catch before and after, and which
  mails are newly caught.

Several rules may change in one proposal. The person's Accept is what
stores it (`assistant/tools/rules.py`).
"""

from __future__ import annotations

import copy
import json
import re
import uuid
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, cast

from pydantic import BaseModel, ConfigDict
from sqlalchemy import Select, select

from mail_verdict.api.assistant_schemas import (
    Chip,
    ItemWarning,
    RuleProposalRule,
    RuleProposalTest,
    WarningCode,
    WarningLevel,
)
from mail_verdict.api.schemas import DiffRow
from mail_verdict.auth.scope import Scope
from mail_verdict.core.line_diff import line_diff
from mail_verdict.database.models import Message
from mail_verdict.pipeline import health as pipeline_health
from mail_verdict.pipeline.context import VerdictView
from mail_verdict.pipeline.document_validation import DocumentValidationError, validate_document
from mail_verdict.pipeline.message_view import MessageView, load_message_view
from mail_verdict.pipeline.stages.match import matches_message
from mail_verdict.rules.describe import rule_sentence, webhook_host

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from mail_verdict.database.connection import DatabaseConnection

# How many of the newest mails a proposal is measured against.
CONTROL_SIZE = 100
# A rule that newly catches more than this many of them is called too broad.
TOO_BROAD_NEWLY_CAUGHT = CONTROL_SIZE // 2
_PREVIEW_EXAMPLES = 5

# The keys a match stage may carry; anything else is a model invention.
_STAGE_KEYS = frozenset({"stage_id", "type", "name", "config", "enabled", "halt", "accounts"})

# What each effect that deserves a second look is called to the person.
_WARNED_EFFECTS: dict[str, tuple[WarningCode, WarningLevel]] = {
    "expunge": ("permanent_delete", "danger"),
    "webhook": ("webhook", "danger"),
    "notify": ("notify", "caution"),
    "record_verdict": ("pipeline_effect", "caution"),
    "enqueue_order": ("pipeline_effect", "caution"),
}


class RuleProposalRefused(ValueError):
    """The edits cannot become rules, for a reason a hand-written rule
    would meet as well. The text goes back to the model."""


# --- What the model asks for ---------------------------------------------------


class RuleEdit(BaseModel):
    """One edit of the rule list.

    `add` needs `name`, `when`, `effects` and `accounts`; `update` changes
    only the fields it carries; `remove` needs nothing but `stage_id`. A
    rule's place changes with `position` (`first` or `last`) or
    `after_stage_id`, on an add or an update.
    """

    model_config = ConfigDict(extra="forbid")

    action: Literal["add", "update", "remove"]
    stage_id: str | None = None
    name: str | None = None
    when: dict[str, Any] | None = None
    effects: list[dict[str, Any]] | None = None
    halt: bool | None = None
    enabled: bool | None = None
    accounts: list[str] | Literal["all"] | None = None
    position: Literal["first", "last"] | None = None
    after_stage_id: str | None = None


# --- The scene -----------------------------------------------------------------


@dataclass(frozen=True)
class RuleScene:
    """What a proposal is worked out against.

    Attributes:
        author: The scope of the person whose rules these are, with their
            real role: validation follows what they could write by hand
        stages: Their current stage list, as the document holds it
        enabled: Whether their document is switched on
        revision: The revision `stages` is
        accounts: Their mail accounts, id to display name
        folders: Each account's folders, folder id to display name
        folder_names: Each account's folder names as the mail server has them
        origin: The mail the chat was opened on, if any
        origin_verdict: Its current verdict
    """

    author: Scope
    stages: list[dict[str, Any]]
    enabled: bool
    revision: int
    accounts: dict[str, str]
    folders: dict[str, str] = field(default_factory=dict)
    folder_names: dict[str, list[str]] = field(default_factory=dict)
    origin: MessageView | None = None
    origin_verdict: VerdictView | None = None


@dataclass(frozen=True)
class RuleChange:
    """One rule the proposal touches. `before` is None for an added rule,
    `after` None for a removed one; a moved rule has both, identical."""

    kind: str
    before: dict[str, Any] | None
    after: dict[str, Any] | None

    @property
    def stage_id(self) -> str:
        return cast("str", (self.after or self.before or {})["stage_id"])

    @property
    def name(self) -> str:
        return cast("str", (self.after or self.before or {})["name"])


@dataclass(frozen=True)
class Proposal:
    """A change checked and worked out, ready to show.

    Attributes:
        base_revision: The revision it was computed against
        enabled: The document's switch, unchanged
        stages: The complete new stage list
        changes: The rules in it that differ from the current list
        title: One line for the card
        rules: Each touched rule with its sentences and difference
        accounts: What the touched rules apply to
        test: The result against the newest mails; None when there are none
        warnings: What the person must not overlook
    """

    base_revision: int
    enabled: bool
    stages: list[dict[str, Any]]
    changes: list[RuleChange]
    title: str
    rules: list[RuleProposalRule]
    accounts: list[Chip]
    test: RuleProposalTest | None
    warnings: list[ItemWarning]


LoadControl = Callable[[Collection[uuid.UUID]], Awaitable[list[MessageView]]]


# --- Statements and matching ---------------------------------------------------


def control_statement(account_ids: Collection[uuid.UUID]) -> Select[Any]:
    """Ids of the newest non-draft, non-expunged messages of the accounts.

    Names its column: `messages` carries bodies and raw source."""
    return (
        select(Message.id)
        .where(
            Message.account_id.in_(account_ids), Message.expunged_at.is_(None),
            Message.is_draft.is_(False),
        )
        .order_by(Message.received_at.desc().nulls_last())
        .limit(CONTROL_SIZE)
    )


async def load_control(
    session: AsyncSession, account_ids: Collection[uuid.UUID],
) -> list[MessageView]:
    """The newest mails of the accounts, as the pipeline sees them."""
    ids = (await session.execute(control_statement(account_ids))).scalars().all()
    views = [await load_message_view(session, mail_id) for mail_id in ids]
    return [v for v in views if v is not None]


def stage_matches(stage: dict[str, Any], view: MessageView, verdict: VerdictView | None) -> bool:
    """Whether a `match` stage's condition holds for a message and the
    stage applies to its account. Independent of `enabled`, and of whether
    the pipeline would still run the stage on a mail already filed away --
    the assistant is asked about mail the owner is looking at, wherever it
    sits."""
    if stage.get("type") != "match":
        return False
    accounts = stage.get("accounts")
    if accounts and str(view.account_id) not in {str(a) for a in accounts}:
        return False
    when = (stage.get("config") or {}).get("when") or {}
    try:
        return matches_message(when, view, verdict)
    except ValueError:
        return False


def hits(stage: dict[str, Any] | None, control: list[MessageView]) -> list[bool]:
    """Per mail of `control`, whether the stage catches it."""
    if stage is None:
        return [False] * len(control)
    return [stage_matches(stage, view, None) for view in control]


def caught_by_any(stages: list[dict[str, Any]], control: list[MessageView]) -> list[bool]:
    """Per mail of `control`, whether any of the stages catches it."""
    return [any(stage_matches(stage, view, None) for stage in stages) for view in control]


def effects_of(stage: dict[str, Any] | None) -> list[Any]:
    """A stage's effect list, empty when it has none."""
    config = (stage or {}).get("config")
    effects = config.get("effects") if isinstance(config, dict) else None
    return effects if isinstance(effects, list) else []


def json_text(value: Any) -> str:
    """A value as the indented JSON the details view shows."""
    return json.dumps(value, indent=2, ensure_ascii=False)


# --- Checking one rule ---------------------------------------------------------


def require_condition_and_effects(config: Any) -> None:
    """
    Raises:
        RuleProposalRefused: `config` is not an object with a non-empty
            `when` and a non-empty `effects` list
    """
    if not isinstance(config, dict):
        raise RuleProposalRefused("'config' must be an object with 'when' and 'effects'")
    if not config.get("when"):
        raise RuleProposalRefused("'config.when' is empty, which would match every mail")
    if not isinstance(config.get("effects"), list) or not config["effects"]:
        raise RuleProposalRefused("'config.effects' must be a non-empty list")


def checked_rule(raw: dict[str, Any], known_accounts: Collection[str]) -> dict[str, Any]:
    """A new or changed match stage, its shape checked field by field.

    Raises:
        RuleProposalRefused: What is wrong with it, naming the rule
    """
    stage_id = raw.get("stage_id")
    if not isinstance(stage_id, str) or not stage_id:
        raise RuleProposalRefused("every rule needs a non-empty 'stage_id'")
    unknown = sorted(set(raw) - _STAGE_KEYS)
    if unknown:
        raise RuleProposalRefused(f"rule {stage_id!r}: unknown keys {unknown}")
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        raise RuleProposalRefused(f"rule {stage_id!r} needs a non-empty 'name'")
    for flag in ("enabled", "halt"):
        if not isinstance(raw.get(flag), bool):
            raise RuleProposalRefused(f"rule {stage_id!r}: {flag!r} must be true or false")
    known = set(known_accounts)
    accounts = raw.get("accounts", "missing")
    if accounts is not None and (
        not isinstance(accounts, list) or not accounts
        or not all(str(a) in known for a in accounts)
    ):
        raise RuleProposalRefused(
            f"rule {stage_id!r}: 'accounts' must be null (every account) or a non-empty list "
            f"of account ids from {sorted(known)}"
        )
    config = raw.get("config")
    try:
        require_condition_and_effects(config)
    except RuleProposalRefused as exc:
        raise RuleProposalRefused(f"rule {stage_id!r}: {exc}") from None
    return {
        "stage_id": stage_id, "type": "match", "name": name.strip(), "config": config,
        "enabled": raw["enabled"], "halt": raw["halt"],
        "accounts": [str(a) for a in accounts] if accounts else None,
    }


# --- Applying edits ------------------------------------------------------------


def _fresh_stage_id(name: str, taken: Collection[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "rule"
    stage_id, n = base, 2
    while stage_id in taken:
        stage_id, n = f"{base}-{n}", n + 1
    return stage_id


def _index_of(stages: list[dict[str, Any]], stage_id: str) -> int:
    for i, stage in enumerate(stages):
        if stage["stage_id"] == stage_id:
            return i
    ids = [s["stage_id"] for s in stages if s["type"] == "match"]
    raise RuleProposalRefused(f"there is no rule {stage_id!r}; the rules are {ids}")


def _existing_rule(stages: list[dict[str, Any]], stage_id: str | None) -> dict[str, Any]:
    if not stage_id:
        raise RuleProposalRefused("'update' and 'remove' need the rule's 'stage_id'")
    stage = stages[_index_of(stages, stage_id)]
    if stage["type"] != "match":
        raise RuleProposalRefused(
            f"only match rules may be changed; {stage_id!r} is a {stage['type']!r} step"
        )
    return stage


def _place(stages: list[dict[str, Any]], stage: dict[str, Any], edit: RuleEdit) -> None:
    """Move `stage` (already in `stages`, or about to be appended) where the
    edit says; no `position` leaves it where it is."""
    if edit.position and edit.after_stage_id:
        raise RuleProposalRefused("give either 'position' or 'after_stage_id', not both")
    if not edit.position and not edit.after_stage_id:
        return
    if edit.after_stage_id == stage["stage_id"]:
        raise RuleProposalRefused("a rule cannot be placed after itself")
    stages[:] = [s for s in stages if s["stage_id"] != stage["stage_id"]]
    if edit.position == "first":
        stages.insert(0, stage)
    elif edit.position == "last":
        stages.append(stage)
    else:
        assert edit.after_stage_id is not None
        stages.insert(_index_of(stages, edit.after_stage_id) + 1, stage)


def _accounts_value(accounts: list[str] | Literal["all"]) -> list[str] | None:
    return None if accounts == "all" else accounts


def apply_edits(
    stages: list[dict[str, Any]], edits: list[RuleEdit], known_accounts: Collection[str],
) -> list[dict[str, Any]]:
    """The stage list after the edits, applied in order, each to what the
    ones before it left. A rule the edits do not touch comes back as it is.

    Raises:
        RuleProposalRefused: An edit that cannot be applied or leaves a
            rule malformed
    """
    result = copy.deepcopy(stages)
    for number, edit in enumerate(edits, start=1):
        try:
            _apply_one(result, edit, known_accounts)
        except RuleProposalRefused as exc:
            raise RuleProposalRefused(f"edit {number}: {exc}") from None
    ids = [s["stage_id"] for s in result]
    duplicate = next((i for i in ids if ids.count(i) > 1), None)
    if duplicate:
        raise RuleProposalRefused(f"stage_id {duplicate!r} is used twice; every rule needs its own")
    return result


def _apply_one(
    stages: list[dict[str, Any]], edit: RuleEdit, known_accounts: Collection[str],
) -> None:
    if edit.action == "remove":
        stage = _existing_rule(stages, edit.stage_id)
        stages.remove(stage)
        return

    if edit.action == "add":
        missing = [
            f for f in ("name", "when", "effects", "accounts") if getattr(edit, f) is None
        ]
        if missing:
            raise RuleProposalRefused(f"a new rule needs {missing}")
        assert edit.name is not None and edit.accounts is not None
        taken = [s["stage_id"] for s in stages]
        if edit.stage_id in taken:
            raise RuleProposalRefused(f"stage_id {edit.stage_id!r} is taken")
        stage = checked_rule(
            {
                "stage_id": edit.stage_id or _fresh_stage_id(edit.name, taken), "type": "match",
                "name": edit.name, "config": {"when": edit.when, "effects": edit.effects},
                "enabled": True if edit.enabled is None else edit.enabled,
                "halt": bool(edit.halt), "accounts": _accounts_value(edit.accounts),
            },
            known_accounts,
        )
        stages.append(stage)
        _place(stages, stage, edit)
        return

    current = _existing_rule(stages, edit.stage_id)
    changes = (
        edit.name, edit.when, edit.effects, edit.halt, edit.enabled, edit.accounts,
        edit.position, edit.after_stage_id,
    )
    if all(c is None for c in changes):
        raise RuleProposalRefused("'update' changes nothing")
    config = dict(current["config"])
    if edit.when is not None:
        config["when"] = edit.when
    if edit.effects is not None:
        config["effects"] = edit.effects
    updated = checked_rule(
        {
            **current, "name": current["name"] if edit.name is None else edit.name,
            "config": config,
            "enabled": current["enabled"] if edit.enabled is None else edit.enabled,
            "halt": current["halt"] if edit.halt is None else edit.halt,
            "accounts": (
                current["accounts"] if edit.accounts is None else _accounts_value(edit.accounts)
            ),
        },
        known_accounts,
    )
    stages[_index_of(stages, updated["stage_id"])] = updated
    _place(stages, updated, edit)


def rule_changes(
    before: list[dict[str, Any]], after: list[dict[str, Any]],
) -> list[RuleChange]:
    """Every rule that differs, in the new order, removed ones last. A rule
    is moved when its content is unchanged but its place among the rules
    both lists share is not."""
    old = {s["stage_id"]: s for s in before}
    new = {s["stage_id"]: s for s in after}
    shared_before = [i for i in old if i in new]
    shared_after = [i for i in new if i in old]
    changes: list[RuleChange] = []
    for stage in after:
        previous = old.get(stage["stage_id"])
        if previous is None:
            changes.append(RuleChange("added", None, stage))
        elif previous != stage:
            changes.append(RuleChange("changed", previous, stage))
        elif (
            stage["type"] == "match"
            and shared_before.index(stage["stage_id"]) != shared_after.index(stage["stage_id"])
        ):
            changes.append(RuleChange("moved", previous, stage))
    changes.extend(RuleChange("removed", s, None) for s in before if s["stage_id"] not in new)
    return changes


def title(changes: list[RuleChange]) -> str:
    """One line for the card: the one rule, or how many of each kind."""
    if len(changes) == 1:
        change = changes[0]
        verb = {
            "added": "New rule", "changed": "Change rule", "moved": "Move rule",
            "removed": "Remove rule",
        }[change.kind]
        return f'{verb} "{change.name}"'
    counts = [
        f"{n} {kind}" for kind in ("added", "changed", "moved", "removed")
        if (n := sum(c.kind == kind for c in changes))
    ]
    return f"Change {len(changes)} rules: {', '.join(counts)}"


def done_sentence(changes: list[RuleChange]) -> str:
    """What was done once the proposal is accepted, for the receipt."""
    if len(changes) == 1:
        change = changes[0]
        verb = {"added": "Added", "changed": "Changed", "moved": "Moved", "removed": "Removed"}
        return f'{verb[change.kind]} rule "{change.name}"'
    return title(changes).replace("Change ", "Changed ", 1)


# --- Working out a proposal -----------------------------------------------------


def _accounts_in_play(scene: RuleScene, changes: list[RuleChange]) -> list[uuid.UUID]:
    """The accounts the touched rules apply to; every account of the person
    for a rule that names none."""
    named: set[str] = set()
    for change in changes:
        for stage in (change.before, change.after):
            if stage is None:
                continue
            if not stage.get("accounts"):
                return [uuid.UUID(a) for a in scene.accounts]
            named |= {str(a) for a in stage["accounts"]}
    return [uuid.UUID(a) for a in scene.accounts if a in named]


async def build_proposal(
    db: DatabaseConnection, scene: RuleScene, edits: list[RuleEdit], load_control_for: LoadControl,
) -> Proposal:
    """
    Apply the edits to the person's rules and check, measure and describe
    the result.

    Args:
        db: Database connection, for the folder check
        scene: The person's rules, accounts and the mail the chat started on
        edits: What the model asked for
        load_control_for: Loads the newest mails of the given accounts

    Raises:
        RuleProposalRefused: The result is not something a hand-written
            rule list could be, or nothing changes
    """
    if not edits:
        raise RuleProposalRefused("no edits given")
    stages = apply_edits(scene.stages, edits, scene.accounts)
    changes = rule_changes(scene.stages, stages)
    if not changes:
        raise RuleProposalRefused("the edits change nothing")
    written = [c.after for c in changes if c.after is not None and c.kind != "moved"]
    await _check_as_by_hand(db, scene, stages, {s["stage_id"] for s in written})

    control = await load_control_for(_accounts_in_play(scene, changes))
    return Proposal(
        base_revision=scene.revision, enabled=scene.enabled, stages=stages, changes=changes,
        title=title(changes), rules=[_rule_out(scene, c) for c in changes],
        accounts=_account_chips(scene, changes), test=_test(scene, changes, control),
        warnings=_warnings(scene, stages, changes, control),
    )


async def _check_as_by_hand(
    db: DatabaseConnection, scene: RuleScene, stages: list[dict[str, Any]], written: set[str],
) -> None:
    """What the write endpoint would refuse: the document's own validation,
    then a target folder that does not exist."""
    try:
        definitions = validate_document(
            {"enabled": scene.enabled, "stages": stages}, scope=scene.author,
        )
    except DocumentValidationError as exc:
        raise RuleProposalRefused("; ".join(exc.problems)) from None

    unresolved = [
        e for e in await pipeline_health.compute_health(
            db, [d for d in definitions if d.stage_id in written],
            account_ids=[uuid.UUID(a) for a in scene.accounts],
        ) if not e.ok
    ]
    if unresolved:
        entry = unresolved[0]
        names = sorted(scene.folder_names.get(str(entry.account_id), []))
        raise RuleProposalRefused(
            f"rule {entry.stage_id!r}: folder {entry.reference!r} does not exist in account "
            f"{entry.account_id}; its folders: {names}"
        )


def sentence_of(scene: RuleScene, stage: dict[str, Any]) -> str:
    """The rule as the Rules page words it."""
    return rule_sentence(stage, scene.folders.get)


def rule_chip(scene: RuleScene, stage: dict[str, Any], *, missing: bool = False) -> Chip:
    """A pointer at a rule, its sentence as the detail."""
    return Chip(
        kind="rule", id=stage["stage_id"], label=stage["name"],
        detail=sentence_of(scene, stage), missing=missing,
    )


def _rule_out(scene: RuleScene, change: RuleChange) -> RuleProposalRule:
    moved = change.kind == "moved"
    before = json_text(change.before) if change.before is not None and not moved else None
    after = json_text(change.after) if change.after is not None else None
    return RuleProposalRule(
        change=change.kind,  # type: ignore[arg-type]
        stage_id=change.stage_id, name=change.name,
        sentence_before=sentence_of(scene, change.before) if change.before else None,
        sentence_after=sentence_of(scene, change.after) if change.after else None,
        text_before=before, text_after=after,
        diff=[] if moved else [DiffRow.model_validate(r) for r in line_diff(before, after)],
    )


def _account_chips(scene: RuleScene, changes: list[RuleChange]) -> list[Chip]:
    ids = [str(a) for a in _accounts_in_play(scene, changes)]
    return [
        Chip(kind="account", id=a, label=scene.accounts[a], account_id=uuid.UUID(a))
        for a in ids
    ]


def _mail_chip(view: MessageView) -> Chip:
    return Chip(
        kind="mail", id=str(view.message_id), label=view.subject or "(no subject)",
        detail=view.from_addr, account_id=view.account_id, folder_id=view.folder.id,
        date=view.received_at,
    )


def _test(
    scene: RuleScene, changes: list[RuleChange], control: list[MessageView],
) -> RuleProposalTest | None:
    """What the touched rules catch among the newest mails, together,
    before and after."""
    if not control:
        return None
    before_hits = caught_by_any([c.before for c in changes if c.before is not None], control)
    after_stages = [c.after for c in changes if c.after is not None]
    after_hits = caught_by_any(after_stages, control)
    origin = scene.origin
    return RuleProposalTest(
        sample_size=len(control), matched_before=sum(before_hits), matched_after=sum(after_hits),
        examples=[
            _mail_chip(view)
            for view, was, now in zip(control, before_hits, after_hits, strict=True)
            if now and not was
        ][:_PREVIEW_EXAMPLES],
        catches_origin=(
            None if origin is None
            else any(stage_matches(s, origin, scene.origin_verdict) for s in after_stages)
        ),
    )


def _effect_text(name: str, kind: str, effect: Any) -> str:
    value = effect.get(kind) if isinstance(effect, dict) else None
    match kind:
        case "expunge":
            return f'Rule "{name}" deletes matching mail for good; that cannot be undone.'
        case "webhook":
            hook = value.get("name") if isinstance(value, dict) else None
            host = webhook_host(value.get("url")) if isinstance(value, dict) else None
            target = f'the webhook "{hook}"' if hook else "a webhook"
            return f'Rule "{name}" sends matching mail to {target}' + (
                f" at {host}." if host else "."
            )
        case "notify":
            return f'Rule "{name}" raises a notification for each matching mail.'
        case "record_verdict":
            return f'Rule "{name}" records a spam verdict for matching mail itself.'
        case _:
            return f'Rule "{name}" sends matching mail to the orders list.'


def _warnings(
    scene: RuleScene, stages: list[dict[str, Any]], changes: list[RuleChange],
    control: list[MessageView],
) -> list[ItemWarning]:
    """Never refuses. A rule the proposal adds, changes or moves that
    carries an effect worth a second look, a rule that would have caught a
    large share of the newest mails, and, for the mail the chat started on,
    a rule an earlier one makes unreachable and a proposal that does not
    touch it."""
    warnings: list[ItemWarning] = []
    origin = scene.origin
    if origin is not None and not any(
        stage is not None and stage_matches(stage, origin, scene.origin_verdict)
        for change in changes for stage in (change.before, change.after)
    ):
        warnings.append(ItemWarning(
            code="misses_origin", level="caution",
            text="None of these rules would catch the mail you started from, before or after "
            "the change.",
        ))

    for change in changes:
        stage = change.after
        if stage is None:
            continue
        caught = sum(hits(stage, control))
        scale = (
            f" It would have caught {caught} of your last {len(control)} mails." if control else ""
        )
        seen: set[str] = set()
        for effect in effects_of(stage):
            kind = next(iter(effect), None) if isinstance(effect, dict) else None
            if kind not in _WARNED_EFFECTS or kind in seen:
                continue
            seen.add(kind)
            code, level = _WARNED_EFFECTS[kind]
            warnings.append(ItemWarning(
                code=code, level=level, text=_effect_text(change.name, kind, effect) + scale,
                stage_id=change.stage_id,
            ))
        if change.kind != "moved":
            was = sum(hits(change.before, control))
            if caught - was > TOO_BROAD_NEWLY_CAUGHT:
                warnings.append(ItemWarning(
                    code="too_broad", level="danger", stage_id=change.stage_id,
                    text=f'Rule "{change.name}" would have caught {caught} of your last '
                    f"{len(control)} mails (now {was}). That is a large share; check it is "
                    "what you want.",
                ))

    if origin is not None:
        touched = {c.stage_id for c in changes if c.after is not None}
        stoppers: list[dict[str, Any]] = []
        for stage in stages:
            if not stage.get("enabled", True):
                continue
            if not stage_matches(stage, origin, scene.origin_verdict):
                continue
            if stage["stage_id"] in touched and stoppers:
                warnings.append(ItemWarning(
                    code="shadowed", level="caution", stage_id=stage["stage_id"],
                    text=f'Rule "{stoppers[0]["name"]}" already stops the mail you started from '
                    f'earlier in the list, so "{stage["name"]}" would not be reached for it.',
                ))
            if stage.get("halt"):
                stoppers.append(stage)

    return sorted(warnings, key=lambda w: w.level != "danger")

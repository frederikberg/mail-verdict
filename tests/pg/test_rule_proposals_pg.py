"""
The rule tools against a real Postgres: reading the rules, a proposal that
waits as a plan, the accept that stores exactly the rules the plan showed, the
refusals that need the database, a proposal made stale, and undo. Every
assertion is scoped to the user and account this test seeded -- the database is
shared by the whole session.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import contextmanager
from typing import Any, Iterator
from unittest.mock import patch

import pytest
import pytest_asyncio

from mail_verdict.assistant.tools.base import ToolContext
from mail_verdict.assistant.tools.rules import (
    TOOLS,
    ListRulesArgs,
    ProposeRuleChangeArgs,
)
from mail_verdict.database.connection import DatabaseConnection
from mail_verdict.database.models import AssistantChat
from mail_verdict.pipeline.revisions import PipelineRevisionRepository, definition_to_document
from mail_verdict.rules.proposals import RuleEdit, RuleProposalRefused
from tests.helpers.auth import user_scope
from tests.helpers.pipeline_pg import act_for, insert_user, own_account
from tests.pg.test_pipeline_api import _seed_account_and_folder, _seed_message

_LIST, _PROPOSE = TOOLS[0], TOOLS[1]


@contextmanager
def _no_events() -> Iterator[None]:
    with patch("mail_verdict.api.pipeline.get_event_ring", return_value=None):
        yield


class _Setup:
    def __init__(self, db: DatabaseConnection, user: uuid.UUID, account: uuid.UUID,
                 mail: uuid.UUID) -> None:
        self.db, self.user, self.account, self.mail = db, user, account, mail

    def ctx(self, *, admin: bool = False, chat: uuid.UUID | None = None) -> ToolContext:
        return ToolContext(
            db=self.db, scope=user_scope(self.user, [self.account]), owner_is_admin=admin,
            chat_id=chat or uuid.uuid4(), run_id=uuid.uuid4(),
        )

    async def stage_ids(self) -> list[str]:
        definition = await PipelineRevisionRepository(self.db).current(self.user)
        assert definition is not None
        return [s.stage_id for s in definition.stages]

    async def revision(self) -> int:
        definition = await PipelineRevisionRepository(self.db).current(self.user)
        assert definition is not None
        return definition.revision

    async def chat_on_mail(self) -> uuid.UUID:
        async with self.db.session() as session:
            chat = AssistantChat(
                user_id=self.user, headline={}, starter_kind="rule",
                starter={"kind": "rule", "message_id": str(self.mail)},
            )
            session.add(chat)
            await session.flush()
            return chat.id


@pytest_asyncio.fixture()
async def setup(migrated_db: DatabaseConnection) -> AsyncIterator[_Setup]:
    user = await insert_user(migrated_db)
    act_for(user)
    account, folder = await _seed_account_and_folder(migrated_db)
    await own_account(migrated_db, account, user)
    mail = await _seed_message(migrated_db, account_id=account, folder_id=folder)
    yield _Setup(migrated_db, user, account, mail)


def _add(**fields: Any) -> ProposeRuleChangeArgs:
    return ProposeRuleChangeArgs(edits=[RuleEdit(**{
        "action": "add", "name": "Flag sender", "when": {"sender_match": "sender@example.com"},
        "effects": [{"set_flags": {"flagged": True}}], **fields,
    })])


@pytest.mark.asyncio
async def test_list_rules_shows_the_rules_and_only_the_persons_accounts(setup: _Setup) -> None:
    other_account, _ = await _seed_account_and_folder(setup.db)
    result = await _LIST.run(setup.ctx(), ListRulesArgs(), None)
    content = json.loads(result.content)
    assert {a["id"] for a in content["accounts"]} == {str(setup.account)}
    assert str(other_account) not in result.content
    assert content["revision"] == await setup.revision()
    assert content["rules_in_order"] and all("sentence" in r for r in content["rules_in_order"])


@pytest.mark.asyncio
async def test_accept_stores_the_planned_rules_and_undo_restores_them(setup: _Setup) -> None:
    ctx = setup.ctx()
    args = _add(accounts=[str(setup.account)], effects=[{"move": {"folder_name": "INBOX"}}])
    assert _PROPOSE.plan is not None and _PROPOSE.undo is not None

    plan = await _PROPOSE.plan(ctx, args)
    before = await setup.revision()
    assert plan.kind == "rules.change" and plan.warnings == []
    assert plan.card["test"]["sample_size"] == 1 and plan.card["test"]["matched_after"] == 1
    assert plan.guard["base_revision"] == before
    assert await setup.revision() == before  # planning stores nothing

    with _no_events():
        result = await _PROPOSE.run(ctx, args, plan.guard)
    assert not result.is_error
    assert await setup.revision() > before
    assert (await setup.stage_ids())[-1] == plan.guard["stages"][-1]["stage_id"]
    (receipt,) = result.receipts
    assert receipt.icon == "rule" and receipt.undo is not None

    with _no_events():
        assert await _PROPOSE.undo(ctx, receipt.undo) is True
    assert plan.guard["stages"][-1]["stage_id"] not in await setup.stage_ids()
    with _no_events():
        assert await _PROPOSE.undo(ctx, receipt.undo) is False  # already moved on


@pytest.mark.asyncio
async def test_a_missing_target_folder_is_refused_naming_the_real_ones(setup: _Setup) -> None:
    assert _PROPOSE.plan is not None
    args = _add(accounts=[str(setup.account)], effects=[{"move": {"folder_name": "Nowhere"}}])
    with pytest.raises(RuleProposalRefused, match=r"'Nowhere' does not exist.*INBOX"):
        await _PROPOSE.plan(setup.ctx(), args)


@pytest.mark.asyncio
async def test_a_proposal_made_stale_stores_nothing(setup: _Setup) -> None:
    assert _PROPOSE.plan is not None
    ctx = setup.ctx()
    args = _add(accounts=[str(setup.account)])
    plan = await _PROPOSE.plan(ctx, args)

    # The person edits their rules by hand while the card waits.
    repo = PipelineRevisionRepository(setup.db)
    current = await repo.current(setup.user)
    assert current is not None
    await repo.append(setup.user, definition_to_document(current), note="by hand")
    moved_to = await setup.revision()

    with _no_events():
        result = await _PROPOSE.run(ctx, args, plan.guard)
    assert result.is_error and result.stale and result.receipts == []
    assert await setup.revision() == moved_to
    assert plan.guard["stages"][-1]["stage_id"] not in await setup.stage_ids()


@pytest.mark.asyncio
async def test_an_account_that_is_not_the_persons_is_refused(setup: _Setup) -> None:
    assert _PROPOSE.plan is not None
    foreign, _ = await _seed_account_and_folder(setup.db)
    with pytest.raises(RuleProposalRefused, match="account ids"):
        await _PROPOSE.plan(setup.ctx(), _add(accounts=[str(foreign)]))


@pytest.mark.asyncio
async def test_a_webhook_follows_the_owners_role(setup: _Setup) -> None:
    assert _PROPOSE.plan is not None
    args = _add(
        accounts=[str(setup.account)],
        effects=[{"webhook": {"name": "n", "url": "https://example.com/hook"}}],
    )
    with pytest.raises(RuleProposalRefused, match="only an administrator"):
        await _PROPOSE.plan(setup.ctx(admin=False), args)
    plan = await _PROPOSE.plan(setup.ctx(admin=True), args)
    assert [w.code for w in plan.warnings] == ["webhook"]


@pytest.mark.asyncio
async def test_a_chat_opened_on_a_mail_is_told_when_the_proposal_misses_it(setup: _Setup) -> None:
    assert _PROPOSE.plan is not None
    chat = await setup.chat_on_mail()
    args = _add(accounts=[str(setup.account)], when={"sender_domain": "elsewhere.example"})
    plan = await _PROPOSE.plan(setup.ctx(chat=chat), args)
    assert [w.code for w in plan.warnings] == ["misses_origin"]
    hit = await _PROPOSE.plan(setup.ctx(chat=chat), _add(accounts=[str(setup.account)]))
    assert hit.warnings == [] and hit.card["test"]["catches_origin"] is True

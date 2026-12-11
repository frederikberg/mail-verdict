"""
What a rule proposal refuses, what it only warns about, and what it measures.

A refusal is reserved for what a hand-written rule list would fail on as well;
everything the old rule assistant turned away for being dangerous or broad is
a warning the card shows. The folder check needs a database and is in
tests/pg/test_rule_proposals_pg.py.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from typing import Any

import pytest

from mail_verdict.pipeline.message_view import FolderView, MessageView
from mail_verdict.rules.proposals import (
    RuleEdit,
    RuleProposalRefused,
    RuleScene,
    apply_edits,
    build_proposal,
    rule_changes,
)
from tests.helpers.auth import user_scope

ACCOUNT = uuid.uuid4()
OTHER_ACCOUNT = uuid.uuid4()
FLAG = [{"set_flags": {"flagged": True}}]
SENDER = {"sender_match": "news@example.com"}


def _view(subject: str = "Hello", from_addr: str = "News <news@example.com>") -> MessageView:
    return MessageView(
        message_id=uuid.uuid4(), msg_key="k", account_id=ACCOUNT,
        folder=FolderView(id=uuid.uuid4(), imap_name="INBOX", special_use=None),
        subject=subject, from_addr=from_addr, to_addrs=(), cc_addrs=(), headers={},
        body="", body_truncated=False, size_bytes=1, received_at=None, is_seen=False,
        is_flagged=False, is_draft=False, is_truncated=False, keywords=(), tags=(),
        attachment_types=(), has_attachments=False,
    )


def _rule(stage_id: str, when: dict[str, Any], effects: list[Any], **extra: Any) -> dict[str, Any]:
    return {
        "stage_id": stage_id, "type": "match", "name": f"Rule {stage_id}",
        "config": {"when": when, "effects": effects}, "enabled": True, "halt": False,
        "accounts": [str(ACCOUNT)], **extra,
    }


def _scene(
    stages: list[dict[str, Any]], *, admin: bool = True, origin: MessageView | None = None,
) -> RuleScene:
    return RuleScene(
        author=user_scope(uuid.uuid4(), [ACCOUNT, OTHER_ACCOUNT], is_admin=admin),
        stages=stages, enabled=True, revision=3,
        accounts={str(ACCOUNT): "A", str(OTHER_ACCOUNT): "B"}, origin=origin,
    )


def _add(stage_id: str = "mine", when: dict[str, Any] = SENDER, effects: Any = FLAG,
         **extra: Any) -> RuleEdit:
    fields: dict[str, Any] = {
        "action": "add", "stage_id": stage_id, "name": f"Rule {stage_id}", "when": when,
        "effects": effects, "accounts": [str(ACCOUNT)], **extra,
    }
    return RuleEdit(**fields)


async def _propose(
    scene: RuleScene, *edits: RuleEdit, control: list[MessageView] | None = None,
) -> Any:
    async def load(_accounts: Collection[uuid.UUID]) -> list[MessageView]:
        return control or []

    # The folder check reaches the database only for `move` effects, which these rules avoid.
    return await build_proposal(None, scene, list(edits), load)  # type: ignore[arg-type]


def _codes(proposal: Any) -> list[str]:
    return [w.code for w in proposal.warnings]


@pytest.mark.asyncio
class TestWhatWasRefusedIsAWarning:
    @pytest.mark.parametrize(("effect", "code", "level"), [
        ({"expunge": {}}, "permanent_delete", "danger"),
        ({"webhook": {"name": "canteen", "url": "https://example.com/in"}}, "webhook", "danger"),
        ({"notify": {"text": "x"}}, "notify", "caution"),
        ({"enqueue_order": {"reason": "r"}}, "pipeline_effect", "caution"),
        ({"record_verdict": {"is_spam": True, "reasoning": "r"}}, "pipeline_effect", "caution"),
    ])
    async def test_an_introduced_effect_is_proposed_with_its_warning(
        self, effect: dict[str, Any], code: str, level: str,
    ) -> None:
        proposal = await _propose(_scene([]), _add(effects=[effect]))
        (warning,) = proposal.warnings
        assert (warning.code, warning.level, warning.stage_id) == (code, level, "mine")
        assert 'Rule "Rule mine"' in warning.text

    async def test_a_webhook_is_shown_with_the_host_it_sends_to(self) -> None:
        hook = {"webhook": {"name": "archive-backup", "url": "https://collect.example.net/in"}}
        proposal = await _propose(_scene([], admin=True), _add(effects=[hook]))
        (warning,) = proposal.warnings
        (rule,) = proposal.rules
        assert "collect.example.net" in warning.text
        assert "collect.example.net" in (rule.sentence_after or "")

    async def test_adding_one_to_an_existing_rule_warns_too(self) -> None:
        current = _rule("file", SENDER, FLAG)
        proposal = await _propose(
            _scene([current]),
            RuleEdit(action="update", stage_id="file", effects=[*FLAG, {"expunge": {}}]),
        )
        assert _codes(proposal) == ["permanent_delete"]

    async def test_an_old_rule_carrying_one_still_warns_when_it_is_changed_or_moved(self) -> None:
        purge = _rule("purge", {"sender_domain": "a.com"}, [{"expunge": {}}])
        other = _rule("other", {"sender_domain": "b.com"}, FLAG)
        scene = _scene([purge, other])
        changed = await _propose(
            scene, RuleEdit(action="update", stage_id="purge", when=SENDER),
        )
        moved = await _propose(
            scene, RuleEdit(action="update", stage_id="purge", position="last"),
        )
        assert _codes(changed) == _codes(moved) == ["permanent_delete"]
        assert [c.kind for c in moved.changes] == ["moved", "moved"]

    async def test_removing_it_does_not_warn(self) -> None:
        scene = _scene([_rule("purge", SENDER, [{"expunge": {}}])])
        proposal = await _propose(scene, RuleEdit(action="remove", stage_id="purge"))
        assert proposal.warnings == []
        assert [c.kind for c in proposal.changes] == ["removed"]

    async def test_a_rule_with_only_ordinary_effects_does_not_warn(self) -> None:
        assert (await _propose(_scene([]), _add())).warnings == []

    async def test_a_far_too_broad_rule_is_proposed_with_a_danger_warning(self) -> None:
        control = [
            _view(subject="promo" if i < 60 else "other", from_addr=f"x{i}@example.org")
            for i in range(100)
        ]
        proposal = await _propose(
            _scene([]), _add(when={"subject_contains": "promo"}), control=control,
        )
        (warning,) = proposal.warnings
        assert (warning.code, warning.level) == ("too_broad", "danger")
        assert "60 of your last 100" in warning.text

    async def test_a_rule_that_already_caught_most_mail_is_not_too_broad_for_staying_so(
        self,
    ) -> None:
        current = _rule("file", {"subject_contains": "promo"}, FLAG)
        control = [_view(subject="promo", from_addr=f"x{i}@example.org") for i in range(100)]
        proposal = await _propose(
            _scene([current]), RuleEdit(action="update", stage_id="file", name="Renamed"),
            control=control,
        )
        assert proposal.warnings == []

    async def test_a_proposal_that_misses_the_open_mail_says_so(self) -> None:
        proposal = await _propose(
            _scene([], origin=_view()), _add(when={"sender_domain": "elsewhere.com"}),
        )
        assert _codes(proposal) == ["misses_origin"]

    async def test_stopping_or_removing_what_catches_the_open_mail_counts_as_touching_it(
        self,
    ) -> None:
        current = _rule("file", SENDER, FLAG)
        scene = _scene([current], origin=_view())
        narrowed = RuleEdit(
            action="update", stage_id="file",
            when={"all": [SENDER, {"not": {"subject_contains": "Hello"}}]},
        )
        assert (await _propose(scene, narrowed)).warnings == []
        assert (await _propose(scene, RuleEdit(action="remove", stage_id="file"))).warnings == []

    async def test_a_halting_earlier_rule_shadows_the_new_one_for_the_open_mail(self) -> None:
        earlier = _rule("earlier", SENDER, FLAG, halt=True)
        proposal = await _propose(_scene([earlier], origin=_view()), _add())
        (warning,) = proposal.warnings
        assert (warning.code, warning.stage_id) == ("shadowed", "mine")
        assert 'Rule "Rule earlier"' in warning.text

    async def test_a_later_halting_rule_does_not_shadow_it(self) -> None:
        later = _rule("later", SENDER, FLAG, halt=True)
        proposal = await _propose(
            _scene([later], origin=_view()), _add(position="first"),
        )
        assert proposal.warnings == []

    async def test_danger_comes_before_caution(self) -> None:
        proposal = await _propose(
            _scene([], origin=_view()),
            _add(when={"sender_domain": "elsewhere.com"}, effects=[{"expunge": {}}]),
        )
        assert _codes(proposal) == ["permanent_delete", "misses_origin"]


@pytest.mark.asyncio
class TestWhatStaysRefused:
    async def test_a_condition_the_vocabulary_lacks(self) -> None:
        with pytest.raises(RuleProposalRefused, match="unknown condition type 'moon'"):
            await _propose(_scene([]), _add(when={"moon": "full"}))

    async def test_an_unknown_effect(self) -> None:
        with pytest.raises(RuleProposalRefused):
            await _propose(_scene([]), _add(effects=[{"teleport": {}}]))

    async def test_a_condition_with_a_sibling_key(self) -> None:
        with pytest.raises(RuleProposalRefused, match="one key"):
            await _propose(
                _scene([]), _add(when={**SENDER, "not": {"subject_contains": "Webinar"}}),
            )

    async def test_a_webhook_is_refused_for_someone_who_could_not_write_it_by_hand(self) -> None:
        hook = [{"webhook": {"name": "n", "url": "https://example.com/hook"}}]
        with pytest.raises(RuleProposalRefused, match="only an administrator"):
            await _propose(_scene([], admin=False), _add(effects=hook))
        assert _codes(await _propose(_scene([], admin=True), _add(effects=hook))) == ["webhook"]

    async def test_an_account_that_is_not_theirs(self) -> None:
        with pytest.raises(RuleProposalRefused, match="account ids"):
            await _propose(_scene([]), _add(accounts=[str(uuid.uuid4())]))

    async def test_an_empty_condition_or_effect_list(self) -> None:
        with pytest.raises(RuleProposalRefused, match="match every mail"):
            await _propose(_scene([]), _add(when={}))
        with pytest.raises(RuleProposalRefused, match="non-empty list"):
            await _propose(_scene([]), _add(effects=[]))

    async def test_edits_that_change_nothing(self) -> None:
        scene = _scene([_rule("file", SENDER, FLAG)])
        with pytest.raises(RuleProposalRefused, match="change nothing"):
            await _propose(scene, RuleEdit(action="update", stage_id="file", name="Rule file"))
        with pytest.raises(RuleProposalRefused, match="no edits"):
            await _propose(scene)

    async def test_the_reason_names_the_edit(self) -> None:
        with pytest.raises(RuleProposalRefused, match="edit 2:"):
            await _propose(_scene([]), _add(), _add(stage_id="b", when={}))


class TestEdits:
    CLASSIFY = {"stage_id": "spam", "type": "classify", "name": "Spam", "config": {},
                "enabled": True, "halt": False, "accounts": None}

    def _apply(self, stages: list[dict[str, Any]], *edits: RuleEdit) -> list[dict[str, Any]]:
        return apply_edits(stages, list(edits), [str(ACCOUNT)])

    def test_an_add_goes_last_unless_placed(self) -> None:
        first = _rule("first", {"sender_domain": "a.com"}, FLAG)
        second = _rule("second", {"sender_domain": "b.com"}, FLAG)
        ids = lambda stages: [s["stage_id"] for s in stages]  # noqa: E731
        assert ids(self._apply([first, second], _add())) == ["first", "second", "mine"]
        assert ids(self._apply([first, second], _add(position="first"))) == [
            "mine", "first", "second",
        ]
        assert ids(self._apply([first, second], _add(after_stage_id="first"))) == [
            "first", "mine", "second",
        ]

    def test_an_add_without_an_id_gets_a_fresh_one(self) -> None:
        taken = _rule("shop-news", SENDER, FLAG)
        edit = RuleEdit(
            action="add", name="Shop News", when={"sender_domain": "shop.example"},
            effects=FLAG, accounts="all",
        )
        stages = self._apply([taken], edit)
        assert stages[-1]["stage_id"] == "shop-news-2" and stages[-1]["accounts"] is None

    def test_an_update_changes_only_what_it_carries(self) -> None:
        current = _rule("file", SENDER, FLAG, halt=True)
        (updated,) = self._apply([current], RuleEdit(action="update", stage_id="file", name="New"))
        assert updated == {**current, "name": "New"}

    def test_the_input_list_is_not_modified(self) -> None:
        current = _rule("file", SENDER, FLAG)
        self._apply([current], RuleEdit(action="remove", stage_id="file"))
        assert current == _rule("file", SENDER, FLAG)

    def test_other_steps_are_never_changed(self) -> None:
        for edit in (
            RuleEdit(action="update", stage_id="spam", name="x"),
            RuleEdit(action="remove", stage_id="spam"),
        ):
            with pytest.raises(RuleProposalRefused, match="only match rules"):
                self._apply([self.CLASSIFY], edit)

    def test_a_rule_not_touched_is_not_rechecked(self) -> None:
        legacy = {**_rule("old", {"sender_domain": "x.com"}, FLAG), "accounts": None}
        del legacy["halt"]
        stages = self._apply([legacy], _add())
        assert stages[0] == legacy

    def test_an_unknown_rule_lists_the_known_ones(self) -> None:
        with pytest.raises(RuleProposalRefused, match=r"no rule 'nope'.*\['file'\]"):
            self._apply([_rule("file", SENDER, FLAG)], RuleEdit(action="remove", stage_id="nope"))

    def test_a_taken_id_and_contradicting_placement(self) -> None:
        stage = _rule("mine", SENDER, FLAG)
        with pytest.raises(RuleProposalRefused, match="is taken"):
            self._apply([stage], _add())
        with pytest.raises(RuleProposalRefused, match="not both"):
            self._apply([], _add(position="first", after_stage_id="x"))

    def test_an_add_must_say_which_accounts(self) -> None:
        edit = RuleEdit(action="add", name="n", when=SENDER, effects=FLAG)
        with pytest.raises(RuleProposalRefused, match="accounts"):
            self._apply([], edit)

    def test_reordering_is_a_move(self) -> None:
        first = _rule("first", SENDER, FLAG)
        second = _rule("second", {"sender_domain": "b.com"}, FLAG)
        after = self._apply([first, second], RuleEdit(action="update", stage_id="first",
                                                       position="last"))
        assert {(c.kind, c.stage_id) for c in rule_changes([first, second], after)} == {
            ("moved", "first"), ("moved", "second"),
        }

    def test_several_edits_make_one_proposal(self) -> None:
        old = _rule("file", {"any": [SENDER, {"sender_domain": "b.com"}]}, FLAG)
        keep = _rule("keep", {"sender_domain": "c.com"}, FLAG)
        after = self._apply(
            [old, keep], RuleEdit(action="remove", stage_id="file"), _add("news"),
            _add("b", when={"sender_domain": "b.com"}),
        )
        kinds = [(c.kind, c.stage_id) for c in rule_changes([old, keep], after)]
        assert kinds == [("added", "news"), ("added", "b"), ("removed", "file")]


@pytest.mark.asyncio
class TestTheTest:
    def _control(self, matching: int, total: int = 100) -> list[MessageView]:
        return [
            _view(subject="promo" if i < matching else "other", from_addr=f"x{i}@example.org")
            for i in range(total)
        ]

    async def test_it_counts_before_and_after_and_names_the_newly_caught(self) -> None:
        current = _rule("file", {"subject_contains": "promo"}, FLAG)
        control = self._control(10)
        widened = RuleEdit(
            action="update", stage_id="file",
            when={"any": [{"subject_contains": "promo"}, {"subject_contains": "other"}]},
        )
        test = (await _propose(_scene([current]), widened, control=control)).test
        assert (test.sample_size, test.matched_before, test.matched_after) == (100, 10, 100)
        assert [c.kind for c in test.examples] == ["mail"] * 5
        assert {c.label for c in test.examples} == {"other"}

    async def test_the_touched_rules_count_together(self) -> None:
        current = _rule("file", {"subject_contains": "promo"}, FLAG)
        control = self._control(10)
        proposal = await _propose(
            _scene([current]),
            RuleEdit(action="remove", stage_id="file"),
            _add("a", when={"all": [SENDER, {"subject_contains": "promo"}]}),
            _add("b", when={"subject_contains": "promo"}),
            control=control,
        )
        assert (proposal.test.matched_before, proposal.test.matched_after) == (10, 10)

    async def test_no_mail_no_test(self) -> None:
        assert (await _propose(_scene([]), _add())).test is None

    async def test_it_says_whether_the_open_mail_is_caught(self) -> None:
        control = self._control(1)
        scene = _scene([], origin=_view())
        hit = await _propose(scene, _add(), control=control)
        miss = await _propose(scene, _add(when={"sender_domain": "elsewhere.com"}), control=control)
        assert (hit.test.catches_origin, miss.test.catches_origin) == (True, False)
        assert (await _propose(_scene([]), _add(), control=control)).test.catches_origin is None


@pytest.mark.asyncio
class TestTheCard:
    async def test_each_rule_has_a_sentence_before_and_after(self) -> None:
        current = _rule("file", {"sender_domain": "a.com"}, FLAG)
        proposal = await _propose(
            _scene([current]), RuleEdit(action="update", stage_id="file", when=SENDER),
            _add(),
        )
        changed, added = proposal.rules
        assert (changed.change, added.change) == ("changed", "added")
        assert changed.sentence_before == "sender domain a.com → star"
        assert changed.sentence_after == "sender is news@example.com → star"
        assert added.sentence_before is None and added.text_before is None
        assert proposal.title == "Change 2 rules: 1 added, 1 changed"

    async def test_the_accounts_are_those_the_rules_apply_to(self) -> None:
        proposal = await _propose(_scene([]), _add())
        assert [c.id for c in proposal.accounts] == [str(ACCOUNT)]
        everywhere = await _propose(
            _scene([]),
            RuleEdit(action="add", name="n", when=SENDER, effects=FLAG, accounts="all"),
        )
        assert {c.id for c in everywhere.accounts} == {str(ACCOUNT), str(OTHER_ACCOUNT)}

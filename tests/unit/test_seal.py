"""
Sealing without a database: the codec's refusals, which key a value gets, and
the statements the type and the guard refuse to let through.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import case, cast, func, literal, select, tuple_, union, union_all
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import aliased
from sqlalchemy.types import Text

from mail_verdict.database.models import GlacierMessage, Message
from mail_verdict.seal.codec import SealKey, key_id_of
from mail_verdict.seal.errors import (
    AccountNotNamed,
    ForeignValue,
    NoKeysBound,
    NotSealed,
    PersonLocked,
    SealBroken,
    SealedExpression,
)
from mail_verdict.seal.guard import offences
from mail_verdict.seal.keys import KeyRing, KeySet, Unlocked, Vault, sealing_for, unsealed
from mail_verdict.seal.types import BlindIndex, Sealed, stored
from mail_verdict.seal.wire import SealedBytes

_DIALECT = postgresql.dialect()
_SUBJECT = Sealed("message.subject")


def _ring(*account_ids: uuid.UUID, reach: set[uuid.UUID] | None = None) -> KeyRing:
    vault = Vault(
        KeySet(SealKey.generate()), {a: KeySet(SealKey.generate()) for a in account_ids},
    )
    return KeyRing(vault, frozenset(account_ids if reach is None else reach))


class TestCodec:
    @pytest.mark.parametrize("content", [b"", b"x", b"repeat " * 500, bytes(range(256)) * 20])
    def test_a_value_comes_back(self, content: bytes) -> None:
        key = SealKey.generate()
        assert key.open(key.seal(content, "a.b"), "a.b") == content

    def test_the_same_value_never_looks_the_same(self) -> None:
        key = SealKey.generate()
        assert key.seal(b"x", "a.b") != key.seal(b"x", "a.b")

    def test_a_value_moved_to_another_column_does_not_open(self) -> None:
        key = SealKey.generate()
        with pytest.raises(SealBroken):
            key.open(key.seal(b"x", "message.subject"), "message.body_text")

    @pytest.mark.parametrize("position", [3, 12, -1])
    def test_a_changed_byte_does_not_open(self, position: int) -> None:
        key = SealKey.generate()
        sealed = bytearray(key.seal(b"content", "a.b"))
        sealed[position] ^= 1
        with pytest.raises(SealBroken):
            key.open(bytes(sealed), "a.b")

    def test_readable_text_in_a_sealed_column_is_named_as_such(self) -> None:
        with pytest.raises(NotSealed):
            key_id_of(b"Invoice for October, please pay by Friday", "message.subject")

    def test_equal_content_of_two_accounts_hashes_differently(self) -> None:
        one, other = SealKey.generate(), SealKey.generate()
        assert one.blind_hash("<a@b>", "d") == one.blind_hash("<a@b>", "d")
        assert one.blind_hash("<a@b>", "d") != other.blind_hash("<a@b>", "d")
        assert one.blind_hash("<a@b>", "d") != one.blind_hash("<a@b>", "e")


class TestWhoseKey:
    def test_code_acting_for_nobody_can_neither_read_nor_write(self) -> None:
        account = uuid.uuid4()
        with unsealed(_ring(account)):
            sealed = _SUBJECT.process_bind_param("Hello", _DIALECT)
        with pytest.raises(NoKeysBound):
            _SUBJECT.process_result_value(sealed, _DIALECT)
        with pytest.raises(NoKeysBound):
            _SUBJECT.process_bind_param("Hello", _DIALECT)

    def test_locking_reaches_a_ring_that_is_already_in_use(self) -> None:
        ring = _ring(uuid.uuid4())
        with unsealed(ring):
            sealed = _SUBJECT.process_bind_param("Hello", _DIALECT)
            ring.vault.lock()
            with pytest.raises(PersonLocked):
                _SUBJECT.process_result_value(sealed, _DIALECT)

    def test_a_value_of_another_account_of_the_vault_stays_closed_out_of_reach(self) -> None:
        mine, out_of_reach = uuid.uuid4(), uuid.uuid4()
        wide = _ring(mine, out_of_reach)
        with unsealed(wide, out_of_reach):
            sealed = _SUBJECT.process_bind_param("Hello", _DIALECT)
        with unsealed(KeyRing(wide.vault, frozenset({mine}))), pytest.raises(ForeignValue):
            _SUBJECT.process_result_value(sealed, _DIALECT)

    def test_writing_with_several_accounts_needs_one_named(self) -> None:
        one, other = uuid.uuid4(), uuid.uuid4()
        ring = _ring(one, other)
        with unsealed(ring):
            with pytest.raises(AccountNotNamed):
                _SUBJECT.process_bind_param("Hello", _DIALECT)
            with sealing_for(other):
                sealed = _SUBJECT.process_bind_param("Hello", _DIALECT)
            with sealing_for(uuid.uuid4()), pytest.raises(ForeignValue):
                _SUBJECT.process_bind_param("Hello", _DIALECT)
        assert sealed is not None
        assert key_id_of(sealed, "message.subject") == ring.vault.accounts[other].current.key_id


class TestAfterAllLocksWereChanged:
    """The account has a new seal key, the old one and the lookup secret both
    keys were made with."""

    @staticmethod
    def _changed(account: uuid.UUID) -> tuple[KeyRing, KeyRing]:
        lookup = bytes(range(32))
        old, new = (
            SealKey.from_secrets(bytes([i]) * 8, bytes([i]) * 32, lookup) for i in (1, 2)
        )
        person = KeySet(SealKey.generate())
        reach = frozenset({account})
        return (
            KeyRing(Vault(person, {account: KeySet(old)}), reach),
            KeyRing(Vault(person, {account: KeySet(new, (old,))}), reach),
        )

    def test_old_values_open_new_ones_name_the_new_key_and_hashes_stay(self) -> None:
        before, after = self._changed(uuid.uuid4())
        with unsealed(before):
            old_value = _SUBJECT.process_bind_param("Hello", _DIALECT)
            old_hash = BlindIndex("message.subject").process_bind_param("Hello", _DIALECT)
        with unsealed(after):
            assert _SUBJECT.process_result_value(old_value, _DIALECT) == "Hello"
            new_value = _SUBJECT.process_bind_param("Hello", _DIALECT)
            assert BlindIndex("message.subject").process_bind_param("Hello", _DIALECT) == old_hash
        assert new_value is not None
        assert key_id_of(new_value, "message.subject") == bytes([2]) * 8

    def test_newer_keys_reach_a_ring_that_is_already_in_use(self) -> None:
        account = uuid.uuid4()
        before, after = self._changed(account)
        person, held = uuid.uuid4(), Unlocked()
        held.hold(person, before.vault)
        with unsealed(before):
            held.hold(person, after.vault)
            value = _SUBJECT.process_bind_param("Hello", _DIALECT)
        assert value is not None
        assert key_id_of(value, "message.subject") == bytes([2]) * 8


class TestWhatAStatementMayAsk:
    @pytest.mark.parametrize("refused", [
        lambda: Message.body_text == "Hello",
        lambda: Message.body_text != "Hello",
        lambda: Message.body_text.ilike("%hello%"),
        lambda: Message.in_reply_to.in_(["a@b"]),
        lambda: Message.body_text.desc(),
        lambda: Message.body_text + "x",
        lambda: Message.message_id != "<a@b>",
        lambda: Message.raw_headers["return-path"],
    ])
    def test_an_operator_on_sealed_content_is_refused_where_it_is_written(
        self, refused: Any,
    ) -> None:
        with pytest.raises(SealedExpression):
            refused()

    def test_equality_goes_to_the_blind_index_of_the_same_alias(self) -> None:
        twin = aliased(Message)
        assert "message_id_hash" in str(Message.message_id == "<a@b>")
        assert "message_id_hash" in str(Message.message_id.in_(["<a@b>"]))
        joined = str(twin.message_id == Message.message_id)
        assert joined.count("message_id_hash") == 2 and "messages_1" in joined
        assert str(Message.message_id.is_(None)) == "messages.message_id IS NULL"

    @pytest.mark.parametrize("statement", [
        select(func.sha256(Message.raw_source)),
        select(func.coalesce(Message.body_text, "")),
        select(cast(Message.raw_headers, Text)),
        select(Message.id).order_by(Message.body_text),
        select(Message.id).where(literal("x") == Message.body_text),
        select(Message.body_text, func.count()).group_by(Message.body_text),
        select(Message.body_text).distinct(),
        select(Message.id).ext(distinct_on(Message.message_id)),
        select(Message.id).where(tuple_(Message.account_id, Message.message_id).in_([(1, "x")])),
        select(case((Message.is_seen, Message.body_text))),
        select(func.max(Message.body_text).over(partition_by=Message.thread_id)),
        union(select(Message.body_text), select(GlacierMessage.body_text)),
        select(Message.id).where(stored(Message.raw_source) == stored(GlacierMessage.raw_source)),
        select(select(func.lower(Message.body_text).label("s")).subquery().c.s),
    ])
    def test_the_guard_finds_what_no_operator_reveals(self, statement: Any) -> None:
        assert offences(statement)

    @pytest.mark.parametrize("statement", [
        select(Message),
        select(Message.body_text.label("s")).where(Message.message_id == "<a@b>"),
        select(func.count(Message.body_text)).where(Message.body_text.is_not(None)),
        union_all(select(Message.body_text), select(GlacierMessage.body_text)),
        select(aliased(Message, select(Message).subquery())),
        select(Message.id, func.row_number().over(partition_by=Message.thread_id)),
        select(stored(Message.raw_source)),
        select(Message.message_id).ext(distinct_on(Message.message_id_hash)),
    ])
    def test_the_guard_leaves_ordinary_statements_alone(self, statement: Any) -> None:
        assert not offences(statement)


def test_ciphertext_cannot_be_mistaken_for_text() -> None:
    sealed = SealedBytes(SealKey.generate().seal(b"Hello", "a.b"))
    for misuse in (str, lambda v: f"{v}", lambda v: v.decode(), lambda v: b"From: " + v):
        with pytest.raises(SealedExpression):
            misuse(sealed)
    assert "sealed" in repr(sealed)

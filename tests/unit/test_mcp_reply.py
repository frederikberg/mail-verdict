"""
mcp_reply.py's pure derivation logic -- no database needed, unlike
tests/pg/test_mcp_reply_mail_pg.py, which proves the same rules end to
end through the reply_mail tool itself.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from mail_verdict.api.mcp_reply import (
    ForwardDraft,
    ReplyDraft,
    build_quote_wrapper_html,
    derive_forward,
    derive_reply,
    match_identity,
    merge_addresses,
    quoted_plain_text,
)
from mail_verdict.database.models import Identity, Message


def _message(**overrides: object) -> Message:
    defaults: dict[str, object] = {
        "id": uuid.uuid4(),
        "account_id": uuid.uuid4(),
        "folder_id": uuid.uuid4(),
        "thread_id": uuid.uuid4(),
        "from_addr": "Sender Name <sender@example.com>",
        "to_addrs": ["me@example.com"],
        "cc_addrs": None,
        "reply_to": None,
        "subject": "Hello",
        "message_id": "<orig@example.com>",
        "msg_references": None,
        "body_text": "line one\nline two",
        "received_at": datetime(2026, 9, 15, 8, 0, tzinfo=UTC),
    }
    defaults.update(overrides)
    envelope = {
        field: defaults.pop(name, None)
        for name, field in (
            ("subject", "subject"), ("from_addr", "from"), ("to_addrs", "to"),
            ("cc_addrs", "cc"), ("reply_to", "reply_to"),
        )
    }
    return Message(envelope=envelope, **defaults)  # type: ignore[arg-type]


class TestDeriveReply:
    def test_replies_to_the_sender_by_default(self) -> None:
        draft = derive_reply(_message(), [], "reply")
        assert draft.to == ["sender@example.com"]
        assert draft.cc == []

    def test_prefers_reply_to_over_from(self) -> None:
        msg = _message(reply_to="Other <other@example.com>")
        draft = derive_reply(msg, [], "reply")
        assert draft.to == ["other@example.com"]

    def test_reply_to_may_list_several_addresses_quoted_commas_ignored(self) -> None:
        msg = _message(reply_to='"Doe, Jane" <jane@example.com>, "Roe, Sam" <sam@example.com>')
        draft = derive_reply(msg, [], "reply")
        assert draft.to == ["jane@example.com", "sam@example.com"]

    def test_the_quoted_date_is_in_the_writers_zone(self) -> None:
        there = derive_reply(_message(), [], "reply", ZoneInfo("Europe/Berlin"))
        assert there.attribution == "On Tue, 15 Sep 2026, 10:00, Sender Name wrote:"

    def test_subject_gets_a_re_prefix_once(self) -> None:
        assert derive_reply(_message(subject="Hello"), [], "reply").subject == "Re: Hello"
        assert derive_reply(_message(subject="Re: Hello"), [], "reply").subject == "Re: Hello"

    def test_references_chain_appends_the_originals_message_id(self) -> None:
        msg = _message(msg_references=["<a@example.com>"], message_id="<b@example.com>")
        draft = derive_reply(msg, [], "reply")
        assert draft.references == ["<a@example.com>", "<b@example.com>"]

    def test_reply_all_ccs_other_recipients_excluding_own_addresses(self) -> None:
        msg = _message(
            to_addrs=["me@example.com", "other@example.com"], cc_addrs=["third@example.com"],
        )
        draft = derive_reply(msg, ["me@example.com"], "reply_all")
        assert set(draft.cc) == {"other@example.com", "third@example.com"}

    def test_reply_all_never_ccs_the_derived_to_address_again(self) -> None:
        msg = _message(to_addrs=["sender@example.com"])
        draft = derive_reply(msg, [], "reply_all")
        assert "sender@example.com" not in draft.cc

    def test_plain_reply_derives_no_cc_at_all(self) -> None:
        msg = _message(to_addrs=["me@example.com", "other@example.com"])
        draft = derive_reply(msg, [], "reply")
        assert draft.cc == []

    def test_quoted_text_is_appended_to_the_attribution(self) -> None:
        draft = derive_reply(_message(), [], "reply")
        assert draft.quoted_text.startswith(f"\n\n{draft.attribution}\n")
        assert "> line one" in draft.quoted_text
        assert "> line two" in draft.quoted_text

    def test_replying_to_your_own_message_goes_back_to_its_recipients(self) -> None:
        """A message found in Sent has from_addr == one of the account's
        own addresses -- the web UI never reaches this (it only replies to
        inbound mail), but an MCP caller can name any message, and
        replying to yourself would otherwise be a no-op nobody wants."""
        msg = _message(
            from_addr="me@example.com", to_addrs=["them@example.com", "other@example.com"],
        )
        draft = derive_reply(msg, ["me@example.com"], "reply")
        assert set(draft.to) == {"them@example.com", "other@example.com"}

    def test_replying_to_your_own_message_still_excludes_your_own_address(self) -> None:
        msg = _message(from_addr="Me <me@example.com>", to_addrs=["me@example.com"])
        draft = derive_reply(msg, ["me@example.com"], "reply")
        assert draft.to == []

    def test_own_message_match_is_case_insensitive(self) -> None:
        msg = _message(from_addr="ME@Example.com", to_addrs=["them@example.com"])
        draft = derive_reply(msg, ["me@example.com"], "reply")
        assert draft.to == ["them@example.com"]


class TestDeriveForward:
    def test_subject_gets_an_fwd_prefix_once(self) -> None:
        assert derive_forward(_message(subject="Hello")).subject == "Fwd: Hello"
        assert derive_forward(_message(subject="Fwd: Hello")).subject == "Fwd: Hello"

    def test_carries_the_original_headers_in_its_attribution(self) -> None:
        msg = _message(from_addr="a@example.com", to_addrs=["b@example.com"], subject="X")
        draft = derive_forward(msg)
        assert "From: a@example.com" in draft.attribution
        assert "To: b@example.com" in draft.attribution
        assert "Subject: X" in draft.attribution


class TestQuotedPlainText:
    def test_prefixes_every_line_with_a_quote_marker(self) -> None:
        out = quoted_plain_text("a\nb", "On x wrote:")
        assert out == "\n\nOn x wrote:\n> a\n> b"

    def test_empty_body_still_produces_the_attribution_line(self) -> None:
        out = quoted_plain_text(None, "On x wrote:")
        assert out == "\n\nOn x wrote:\n> "


class TestBuildQuoteWrapperHtml:
    def test_matches_the_shape_the_web_editors_quote_node_expects(self) -> None:
        out = build_quote_wrapper_html("<p>hi</p>", "On x wrote:")
        assert '<div class="gmail_quote">' in out
        assert '<div class="gmail_attr">On x wrote:</div>' in out
        assert '<blockquote type="cite" class="gmail_quote"' in out
        assert "<p>hi</p>" in out

    def test_a_multiline_attribution_is_joined_with_br_not_newlines(self) -> None:
        out = build_quote_wrapper_html("<p>hi</p>", "line one\nline two")
        assert "line one<br>line two" in out

    def test_escapes_the_attribution_text(self) -> None:
        out = build_quote_wrapper_html("<p>hi</p>", "<script>bad()</script>")
        assert "<script>" not in out
        assert "&lt;script&gt;" in out


class TestMatchIdentity:
    def test_matches_case_insensitively(self) -> None:
        identity = Identity(id=uuid.uuid4(), account_id=uuid.uuid4(), email="a@example.com")
        assert match_identity(["A@Example.com"], [identity]) == identity.id

    def test_prefers_the_first_matching_address_in_order(self) -> None:
        to_identity = Identity(id=uuid.uuid4(), account_id=uuid.uuid4(), email="to@example.com")
        cc_identity = Identity(id=uuid.uuid4(), account_id=uuid.uuid4(), email="cc@example.com")
        result = match_identity(["cc@example.com", "to@example.com"], [to_identity, cc_identity])
        assert result == cc_identity.id

    def test_no_match_returns_none(self) -> None:
        identity = Identity(id=uuid.uuid4(), account_id=uuid.uuid4(), email="a@example.com")
        assert match_identity(["b@example.com"], [identity]) is None


class TestMergeAddresses:
    def test_appends_new_addresses_and_dedupes_case_insensitively(self) -> None:
        assert merge_addresses(["a@example.com"], ["A@Example.com", "b@example.com"]) == [
            "a@example.com", "b@example.com",
        ]

    def test_dedupes_on_the_bare_email_not_the_whole_string(self) -> None:
        assert merge_addresses(["Bob <bob@example.com>"], ["bob@example.com"]) == [
            "Bob <bob@example.com>",
        ]

    def test_none_leaves_the_base_list_untouched(self) -> None:
        assert merge_addresses(["a@example.com"], None) == ["a@example.com"]

    def test_exclude_drops_addresses_already_used_elsewhere(self) -> None:
        """reply_mail dedupes a derived Cc against its own To this way, so
        nobody named in both ends up addressed twice."""
        merged = merge_addresses(
            [], ["a@example.com", "b@example.com"], exclude=["A@Example.com"],
        )
        assert merged == ["b@example.com"]

    def test_exclude_matches_on_the_bare_email_too(self) -> None:
        merged = merge_addresses([], ["bob@example.com"], exclude=["Bob <bob@example.com>"])
        assert merged == []


def test_reply_draft_and_forward_draft_are_plain_dataclasses() -> None:
    """Both are duck-typed identically by reply_mail's own `draft` variable
    (`.attribution`, `.quoted_text`, `.subject`) -- guard the shape stays
    that way."""
    reply = ReplyDraft(
        to=[], cc=[], subject="s", quoted_text="q", attribution="a",
        in_reply_to=None, references=None,
    )
    forward = ForwardDraft(subject="s", quoted_text="q", attribution="a")
    for draft in (reply, forward):
        assert draft.subject == "s"
        assert draft.quoted_text == "q"
        assert draft.attribution == "a"

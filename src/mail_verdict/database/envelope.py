"""
The parts of a sealed envelope, under the names the rest of the server uses.

What a list row shows is one sealed value per row, so that a row costs one
opening. A query selects the column (`Message.envelope`) and reads the parts
off it: `Envelope.of(row.envelope).subject`. An entity has them as attributes
(`message.subject`), and so has a calendar entry or contact (`event.summary`)
and an account (`account.imap_host`). None of them can be named in a query:
the database holds one value and cannot look inside.
"""

from __future__ import annotations

from typing import Any, NamedTuple

from mail_verdict.core.snippet import clean_snippet


class Envelope(NamedTuple):
    """What a message says about itself, and the first words of its text."""

    subject: str | None
    from_addr: str | None
    to_addrs: list[str]
    cc_addrs: list[str]
    bcc_addrs: list[str]
    reply_to: str | None
    snippet: str | None
    # The names the recipients were written with, by address.
    names: dict[str, str]

    @classmethod
    def of(cls, stored: dict[str, Any]) -> Envelope:
        """Read an opened `envelope` value."""
        return cls(
            stored.get("subject"), stored.get("from"), stored.get("to") or [],
            stored.get("cc") or [], stored.get("bcc") or [], stored.get("reply_to"),
            stored.get("snippet"), stored.get("names") or {},
        )


class HasEnvelope:
    """The parts of `envelope` as attributes of a message entity."""

    envelope: Any

    @property
    def subject(self) -> str | None:
        """The subject line."""
        return Envelope.of(self.envelope).subject

    @property
    def from_addr(self) -> str | None:
        """The sender."""
        return Envelope.of(self.envelope).from_addr

    @property
    def to_addrs(self) -> list[str]:
        """Who it was sent to."""
        return Envelope.of(self.envelope).to_addrs

    @property
    def cc_addrs(self) -> list[str]:
        """Who got a copy."""
        return Envelope.of(self.envelope).cc_addrs

    @property
    def bcc_addrs(self) -> list[str]:
        """Who got a hidden copy, on mail sent from here."""
        return Envelope.of(self.envelope).bcc_addrs

    @property
    def reply_to(self) -> str | None:
        """Where answers go."""
        return Envelope.of(self.envelope).reply_to

    @property
    def recipient_names(self) -> dict[str, str]:
        """The names the mail gave its recipients, by address."""
        return Envelope.of(self.envelope).names

    @property
    def snippet(self) -> str | None:
        """The first words of the text, as a list shows them."""
        envelope = Envelope.of(self.envelope)
        return clean_snippet(envelope.snippet, envelope.subject)


class HasDavEnvelope:
    """The parts of `envelope` as attributes of a calendar entry or contact."""

    envelope: Any

    def _part(self, name: str) -> Any:
        return (self.envelope or {}).get(name)

    @property
    def uid(self) -> str | None:
        """The UID inside the entry."""
        uid: str | None = self._part("uid")
        return uid

    @property
    def summary(self) -> str | None:
        """An event's title, a contact's name."""
        summary: str | None = self._part("summary")
        return summary

    @property
    def dtstart_tz(self) -> str | None:
        """The time zone name of the start."""
        tz: str | None = self._part("tz")
        return tz

    @property
    def organizer(self) -> str | None:
        """Who organizes the event."""
        organizer: str | None = self._part("organizer")
        return organizer

    @property
    def attendees(self) -> list[dict[str, Any]]:
        """The guests."""
        return self._part("attendees") or []

    @property
    def emails(self) -> list[str]:
        """A contact's addresses."""
        return self._part("emails") or []


class HasChatHeadline:
    """The parts of `headline`, what a row of the list of chats shows, as
    attributes of a chat. Setting one replaces the stored value, which is how
    the change is noticed."""

    headline: Any

    @property
    def title(self) -> str:
        """The chat's name, empty until it has one."""
        return (self.headline or {}).get("title") or ""

    @title.setter
    def title(self, title: str) -> None:
        self.headline = {**(self.headline or {}), "title": title}

    @property
    def preview(self) -> str:
        """Its latest words."""
        return (self.headline or {}).get("preview") or ""

    @preview.setter
    def preview(self, preview: str) -> None:
        self.headline = {**(self.headline or {}), "preview": preview}


def item_refs(payload: dict[str, Any]) -> list[str]:
    """The things a chat item names that can go away without the chat hearing
    of it otherwise: events and contacts by their chips, and the mail a send
    preview sent. As `<kind>:<id>`."""
    refs = set()

    def look(value: Any) -> None:
        if isinstance(value, list):
            for entry in value:
                look(entry)
        elif isinstance(value, dict):
            if value.get("kind") in ("event", "contact") and "label" in value:
                refs.add(f"{value['kind']}:{value.get('id')}")
            for entry in value.values():
                look(entry)

    look(payload)
    if payload.get("outbox_id"):
        refs.add(f"outbox:{payload['outbox_id']}")
    return sorted(refs)


class HasConnection:
    """The parts of a mail account's `connection` that are not secret."""

    connection: Any

    @property
    def imap_host(self) -> str:
        """The server mail is received from."""
        host: str = self.connection["imap"]["host"]
        return host

    @property
    def imap_port(self) -> int:
        """Its port."""
        port: int = self.connection["imap"]["port"]
        return port

    @property
    def imap_user(self) -> str:
        """The user name there."""
        user: str = self.connection["imap"]["user"]
        return user

    @property
    def smtp_host(self) -> str | None:
        """The server mail is sent through, if one is set."""
        return (self.connection["smtp"] or {}).get("host")

    @property
    def smtp_port(self) -> int | None:
        """Its port."""
        return (self.connection["smtp"] or {}).get("port")

    @property
    def smtp_user(self) -> str | None:
        """The user name there."""
        return (self.connection["smtp"] or {}).get("user")


class HasDavConnection:
    """The parts of a calendar and contacts account's `connection` that are
    not secret."""

    connection: Any

    @property
    def url(self) -> str:
        """Where the account is looked for."""
        url: str = self.connection["url"]
        return url

    @property
    def username(self) -> str:
        """The user name there."""
        username: str = self.connection["username"]
        return username


class HasDraft:
    """The parts of `draft` as attributes of a message to send."""

    draft: Any

    def _part(self, name: str) -> Any:
        return (self.draft or {}).get(name)

    @property
    def from_addr(self) -> str | None:
        """The sender; None sends as the account's user name."""
        sender: str | None = self._part("from")
        return sender

    @property
    def to_addrs(self) -> list[str]:
        """Who it goes to."""
        return self._part("to") or []

    @property
    def cc_addrs(self) -> list[str]:
        """Who gets a copy."""
        return self._part("cc") or []

    @property
    def bcc_addrs(self) -> list[str]:
        """Who gets a hidden copy."""
        return self._part("bcc") or []

    @property
    def subject(self) -> str | None:
        """The subject line."""
        subject: str | None = self._part("subject")
        return subject

    @property
    def body_text(self) -> str | None:
        """The text."""
        text: str | None = self._part("body_text")
        return text

    @property
    def body_html(self) -> str | None:
        """The formatted text."""
        html: str | None = self._part("body_html")
        return html

    @property
    def in_reply_to(self) -> str | None:
        """The Message-ID it answers."""
        answered: str | None = self._part("in_reply_to")
        return answered

    @property
    def msg_references(self) -> list[str] | None:
        """The Message-IDs of the conversation so far."""
        return self._part("references") or None


class HasFileMeta:
    """The parts of `meta` as attributes of a file to send."""

    meta: Any

    @property
    def filename(self) -> str | None:
        """The file's name."""
        name: str | None = self.meta["filename"]
        return name

    @property
    def content_type(self) -> str | None:
        """What kind of file it is."""
        kind: str | None = self.meta["content_type"]
        return kind

    @property
    def content_id(self) -> str | None:
        """The name a picture inside the text refers to it by."""
        content_id: str | None = self.meta["content_id"]
        return content_id


class HasHeadline:
    """The parts of `headline`, what a row of the orders list shows, as
    attributes of an order."""

    headline: Any

    @property
    def merchant(self) -> str:
        """Who sold it."""
        merchant: str = self.headline.get("merchant", "")
        return merchant

    @property
    def subject(self) -> str:
        """What was bought or booked."""
        subject: str = self.headline.get("subject", "")
        return subject

    @property
    def status(self) -> str:
        """Where it stands."""
        status: str = self.headline.get("status", "")
        return status

    @property
    def summary_preview(self) -> str:
        """The first words of the summary."""
        preview: str = self.headline.get("preview", "")
        return preview


class HasSnapshot:
    """The parts of `snapshot`, what a mail of an order said when it joined."""

    snapshot: Any

    @property
    def subject(self) -> str:
        """The subject line."""
        subject: str = (self.snapshot or {}).get("subject") or ""
        return subject

    @property
    def from_addr(self) -> str:
        """The sender."""
        sender: str = (self.snapshot or {}).get("from") or ""
        return sender


class HasFactContent:
    """The parts of an order fact's `content`."""

    content: Any

    @property
    def label(self) -> str:
        """What the fact is called."""
        label: str = self.content["label"]
        return label

    @property
    def value(self) -> str:
        """The fact itself."""
        value: str = self.content["value"]
        return value

    @property
    def carrier(self) -> str | None:
        """Who carries a shipment."""
        carrier: str | None = self.content.get("carrier")
        return carrier

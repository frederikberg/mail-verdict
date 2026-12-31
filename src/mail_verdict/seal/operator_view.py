"""
What whoever runs the server can still see, for the Security page.

The list itself is the column classification: this server's models
(`classify.py`) and the sync service's list. A column that is readable shows
its reason here without anybody adding it, and one that becomes sealed is
gone. What is written by hand is only the frame: the headings, the two
sentences each part opens with, and what a table is called there. A table
nobody named is listed under the last heading, in its model's own words.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from mail_verdict.database.models import Base
from mail_verdict.seal.classify import classification, owned_tables

_POSTIMAP = Path(__file__).parent.parent / "postimap" / "classification.json"
# A reason found in this many tables says something about all of them.
_EVERYWHERE = 8


@dataclass(frozen=True)
class _Part:
    """One heading: what is encrypted there, what can be seen in short, and
    the tables under it with what one row of each is, in plain words."""

    id: str
    title: str
    locked: str
    seen: str
    tables: dict[str, str]


_PARTS = (
    _Part(
        "mail", "Your mail",
        "Senders, recipients, subjects, texts, attachments and their names, folder names, your "
        "tags, and the address and password of your mailbox.",
        "How many mails you have, when each one arrived, how large it is, whether you have read, "
        "starred or answered it, and whether it is in the inbox, the trash or another folder.",
        {
            "messages": "Each mail",
            "attachments": "Each attachment",
            "folders": "Each folder",
            "accounts": "Each mailbox",
            "account_owners": "Whose mailbox it is",
            "account_prefs": "Your settings for a mailbox",
            "folder_prefs": "Your settings for a folder",
            "glacier_messages": "Each mail you moved off the mail server",
            "glacier_attachments": "Attachments of mail you moved off the mail server",
            "mail_tags": "Each tag on a mail",
            "retention_entries": "Mail waiting in the trash or junk",
            "identities": "Each address you write from",
            "image_exceptions": "Senders whose pictures you always load",
            "unified_views": "Your combined views",
            "unified_view_folders": "Folders in a combined view",
            "message_action_submissions": "Moving, deleting or marking mail",
        },
    ),
    _Part(
        "sending", "Mail you send",
        "Drafts, recipients, texts and files.",
        "That you are sending something, when, and whether it worked.",
        {
            "outbox": "Each mail on its way out, and each draft",
            "outbox_attachments": "Files of a mail on its way out",
            "outbox_submissions": "Pressing Send",
            "pending_sends": "Mail you can still take back",
            "pending_send_attachments": "Files of mail you can still take back",
        },
    ),
    _Part(
        "calendar", "Calendars and contacts",
        "Titles, places, guests and notes of events, everything about a contact, and the names "
        "of calendars and address books.",
        "When your events start and end, whether they repeat, how many contacts you have, and "
        "whether you accepted an invitation.",
        {
            "dav_objects": "Each event and each contact",
            "dav_collections": "Each calendar and address book",
            "dav_accounts": "Each calendar and contacts account",
            "dav_account_owners": "Whose calendar account it is",
            "calendar_prefs": "Your settings for a calendar",
            "calendar_intake": "Each invitation that came by mail",
            "calendar_replies": "Each answer to an invitation",
            "calendar_event_sources": "Events made from a mail",
            "calendar_links_revision": "Changes to your calendar settings",
            "invitation_set_aside": "Invitations you set aside",
        },
    ),
    _Part(
        "orders", "Orders and tickets",
        "Shops, products, amounts, order and tracking numbers, and the documents.",
        "How many orders and tickets you have, the days they are for, and whether they are "
        "still open.",
        {
            "orders": "Each order or ticket",
            "order_mails": "Each mail of an order",
            "order_documents": "Each document of an order",
            "order_facts": "Each detail read from an order",
            "order_files": "Each file you added",
            "order_jobs": "Reading mail for orders",
        },
    ),
    _Part(
        "sorting", "Spam check, rules and search",
        "Why a mail was judged as it was, your rules, and what the search knows about a mail.",
        "Whether a mail was judged as spam, and when mail was checked.",
        {
            "verdicts": "Each spam decision",
            "pipeline_runs": "Each check of a mail",
            "pipeline_revisions": "Each version of your rules",
            "pipeline_folder_state": "Checking a folder for the first time",
            "message_embeddings": "What the search keeps about a mail",
            "webhook_deliveries": "Passing a mail on to another service by a rule of yours",
            "secrets": "Passwords your rules use",
        },
    ),
    _Part(
        "assistant", "The assistant",
        "What you and the assistant wrote, its notes and the files you gave it.",
        "When you use the assistant and how much.",
        {
            "assistant_chats": "Each chat",
            "assistant_items": "Each entry of a chat",
            "assistant_model_messages": "The conversation as the AI model reads it",
            "assistant_runs": "Each answer",
            "assistant_attachments": "Each file in a chat",
            "assistant_notes": "What the assistant remembers",
            "assistant_secrets": "Passwords typed into a chat",
            "llm_usage": "Each use of an AI model",
        },
    ),
    _Part(
        "alerts", "Notifications",
        "What a notification says.",
        "When you were notified, about which kind of thing, and which devices get notifications.",
        {
            "alerts": "Each notification",
            "push_subscriptions": "Each device that gets notifications",
        },
    ),
    _Part(
        "devices", "You, your devices and sign-ins",
        "The names of your devices and access keys, and the keys to your mail.",
        "Your name and the address you sign in with, how many devices you have, and when each "
        "was last used.",
        {
            "users": "You",
            "sign_ins": "Each sign-in",
            "openers": "Each device, Mail Key or agent key that can unlock",
            "device_sessions": "Each device in use",
            "device_approvals": "Each new device waiting to be let in",
            "unlock_history": "Each time your mail was unlocked",
            "user_identities": "Each access key",
            "access_key_events": "Changes to an access key",
            "user_settings": "Your settings",
            "provider_agreements": "Each AI provider you were asked about",
            "person_keys": "Your keys, themselves locked",
            "account_keys": "The keys of a mailbox, themselves locked",
            "key_holders": "Which version your key has",
        },
    ),
    _Part(
        "service", "How the server does its work",
        "Whatever these entries say about the content of your mail.",
        "What is waiting, what failed and what kind of failure it was.",
        {
            "journal": "Each change, without what changed",
            "journal_cursors": "How far the changes were worked through",
            "journal_floors": "How far old changes were cleared",
            "sync_state": "How far a mailbox was copied",
            "sync_queue": "Changes on their way to your mail server",
            "sync_audit": "Changes sent to your mail server",
            "sync_notifications": "Changes your mail server refused",
            "dav_sync_queue": "Changes on their way to your calendar server",
            "dav_notifications": "Changes your calendar server refused",
            "sign_in_probes": "Testing a mailbox before it is added",
            "folder_replays": "Copying a folder again",
            "queue_state": "Work that can be paused",
            "circuit_breakers": "Outside services that are failing",
            "provider_credentials": "Access to an AI provider",
            "settings": "Settings of the server",
            "usage_export_state": "Reporting how much was used",
            "vapid_keypair": "The key for browser notifications",
            "postimap_info": "Which version is running",
        },
    ),
)

# What no column says. docs/unlock.md has the same in the words of the contract.
_BEYOND = (
    "They could put a changed version of MailVerdict on the server that keeps your keys while "
    "you use it.",
    "With enough effort they could read the server's memory while your mail is open there. The "
    "keys themselves are kept where ordinary tools do not find them.",
    "Your mail provider still has your mail as before. MailVerdict encrypts only its own copy.",
    "Backups made earlier open with the devices and the Mail Key you had at that time. If the "
    "server held a key to your mail then, whoever runs it can open those backups too.",
    "They could listen at the entrance of the server while you use it, where the encryption of "
    "the connection ends.",
)
_SEEN = (
    "Whoever runs this server can see that you have mail, when it arrives and how much it is. "
)
_CLOSED = (
    "They cannot simply open what is in it: that is encrypted with keys that only your devices, "
    "your Mail Key and agents you gave a key unlock."
)
_CUSTODY = (
    "Right now the server itself holds a key to your mail, because your account was prepared for "
    "you. This ends once you have two ways in of your own."
)


@lru_cache(maxsize=1)
def _parts() -> list[dict[str, Any]]:
    """The parts, from the models and the sync service's list."""
    postimap = json.loads(_POSTIMAP.read_text())
    ours = classification(Base.metadata, owned_tables(Base, postimap))
    return describe({**postimap["tables"], **ours["tables"]})


def describe(tables: dict[str, Any]) -> list[dict[str, Any]]:
    """
    A classification in the order and words of the page.

    Args:
        tables: Table name -> its entry, as in docs/classification.json

    Returns:
        A part that holds for everything first, then one per heading
    """
    found_in = Counter(
        reason for table in tables.values() for reason in dict.fromkeys(_visible(table))
    )
    everywhere = [reason for reason, times in found_in.items() if times >= _EVERYWHERE]
    named = {name for part in _PARTS for name in part.tables}
    parts: list[dict[str, Any]] = [{
        "id": "everywhere", "title": "About every entry", "locked": None,
        "seen": "That an entry exists, whose it is and when it was made.",
        "details": [{"about": "Any entry", "visible": everywhere}],
        "compares": False, "can_open": [],
    }]
    for part in _PARTS:
        inside = {name: about for name, about in part.tables.items() if name in tables}
        if part is _PARTS[-1]:
            inside |= {n: _first_sentence(t["holds"]) for n, t in tables.items() if n not in named}
        columns = [c for name in inside for c in tables[name]["columns"].values()]
        details = []
        for name, about in inside.items():
            own = [r for r in dict.fromkeys(_visible(tables[name])) if r not in everywhere]
            if own:
                details.append({"about": about, "visible": own})
        parts.append({
            "id": part.id, "title": part.title, "locked": part.locked, "seen": part.seen,
            "details": details,
            "compares": any(column["form"] in ("hash", "digest") for column in columns),
            "can_open": list(dict.fromkeys(
                column["what"] for column in columns if column.get("key") == "instance"
            )),
        })
    return parts


def _first_sentence(text: str) -> str:
    return text.split(". ")[0].rstrip(".")


def _visible(table: dict[str, Any]) -> list[str]:
    return [c["reason"] for c in table["columns"].values() if c["form"] == "readable"]


def operator_view(*, custody: bool) -> dict[str, Any]:
    """
    What the Security page shows under "What the operator can see".

    Args:
        custody: Whether the server still keeps a way in for this person
    """
    return {
        "summary": _SEEN + ("What is in it is encrypted." if custody else _CLOSED),
        "now": _CUSTODY if custody else None,
        "parts": _parts(),
        "compares_means": (
            "The server keeps fingerprints here. They show that two entries are the same, for "
            "example the same mail in two folders, and not what is in them."
        ),
        "can_open_means": (
            "These are encrypted too, with a key of the server's own. Whoever runs it can open "
            "them."
        ),
        "beyond": list(_BEYOND),
    }

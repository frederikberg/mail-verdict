"""
Contacts: find and read people and address books, create, change and delete
contacts. Groups are the categories a contact carries, so putting someone in
a group is a change of their categories.

Every list a change gives (emails, phones, addresses, urls, categories)
replaces the whole list, so the confirmation shows old and new side by side.
A created contact can be taken back while it is unchanged; a change that
adds, removes or replaces an email address and a deletion always ask.
"""

from __future__ import annotations

import hashlib
from typing import Any
from urllib.parse import quote_plus

from pydantic import BaseModel, Field

from mail_verdict.api.assistant_schemas import FieldChange, ItemWarning
from mail_verdict.api.calendars import list_addressbooks
from mail_verdict.api.contacts import (
    create_contact,
    delete_contact,
    get_contact,
    get_contact_groups,
    list_contacts,
    resolve_contact_by_email,
    search_contacts,
    update_contact,
)
from mail_verdict.api.schemas import (
    ContactAddressIn,
    ContactCreateRequest,
    ContactEmailIO,
    ContactPhoneIO,
    ContactResponse,
    ContactUpdateRequest,
)
from mail_verdict.assistant.tools.base import (
    Plan,
    PlannedChange,
    ReceiptDraft,
    ToolContext,
    ToolResult,
    ToolSpec,
)
from mail_verdict.assistant.tools.common import (
    NOT_FOUND,
    Guard,
    ToolRefusal,
    as_json,
    contact_chip,
    guarded,
    parse_id,
    refused_change,
    refusing,
)
from mail_verdict.calendar.repository import DavObjectRepository

MAPS = "https://www.google.com/maps/search/?api=1&query="


def maps_link(address: str) -> str:
    """A Maps search for an address as written, line breaks as spaces."""
    return MAPS + quote_plus(" ".join(address.split()))


def _fingerprint(contact: ContactResponse) -> str:
    return hashlib.sha256(as_json(contact.model_dump(mode="json")).encode()).hexdigest()


def _detail(contact: ContactResponse) -> dict[str, Any]:
    out = contact.model_dump(mode="json")
    out["contact_id"] = out.pop("id")
    out["addresses"] = [
        {**a, "maps_url": maps_link(a["text"])} for a in out["addresses"]
    ]
    out["has_photo"] = out.pop("photo") is not None
    return out


async def _contact(ctx: ToolContext, contact_id: str) -> ContactResponse:
    with refusing():
        return await get_contact(parse_id(contact_id, "contact_id"), ctx.scope)


# --- Reading ----------------------------------------------------------------


class NoArgs(BaseModel):
    pass


async def _list_addressbooks(ctx: ToolContext, args: NoArgs) -> ToolResult:
    with refusing():
        books = await list_addressbooks(ctx.scope)
    out = [
        {"id": str(b.id), "name": b.display_name, "account": b.dav_account_name,
         "read_only": b.read_only, "contacts": b.total_count}
        for b in books
    ]
    return ToolResult(content=as_json(out), sentence="Looked at your address books")


class SearchContactsArgs(BaseModel):
    query: str = Field(min_length=1, description="A name or an address")


async def _search_contacts(ctx: ToolContext, args: SearchContactsArgs) -> ToolResult:
    with refusing():
        hits = await search_contacts(args.query, ctx.scope, recent=True)
    return ToolResult(
        content=as_json([h.model_dump(mode="json") for h in hits]),
        sentence=f"Looked for {args.query} in your contacts",
    )


class ListContactsArgs(BaseModel):
    query: str | None = Field(default=None, description="Filter by name or address")
    addressbook_id: str | None = None
    group: str | None = Field(default=None, description="A group id from list_contact_groups")
    limit: int = Field(default=20, ge=1, le=50)


async def _list_contacts(ctx: ToolContext, args: ListContactsArgs) -> ToolResult:
    with refusing():
        page = await list_contacts(
            addressbook_id=parse_id(args.addressbook_id, "addressbook_id")
            if args.addressbook_id else None,
            q=args.query, group=args.group, limit=args.limit, cursor=None, scope=ctx.scope,
        )
    return ToolResult(
        content=as_json([_detail(c) for c in page.contacts]),
        sentence="Looked through your contacts" + (f" for {args.query}" if args.query else ""),
        chips=[contact_chip(c) for c in page.contacts[:10]],
    )


class ContactIdArgs(BaseModel):
    contact_id: str


async def _get_contact(ctx: ToolContext, args: ContactIdArgs) -> ToolResult:
    contact = await _contact(ctx, args.contact_id)
    return ToolResult(
        content=as_json(_detail(contact)), sentence=f"Looked at the contact {contact.summary}",
        chips=[contact_chip(contact)],
    )


class GroupsArgs(BaseModel):
    addressbook_id: str | None = None


async def _list_groups(ctx: ToolContext, args: GroupsArgs) -> ToolResult:
    with refusing():
        groups = await get_contact_groups(
            parse_id(args.addressbook_id, "addressbook_id") if args.addressbook_id else None,
            ctx.scope,
        )
    return ToolResult(
        content=as_json(groups.model_dump(mode="json")), sentence="Looked at your contact groups",
    )


class ByAddressArgs(BaseModel):
    email: str


async def _find_by_address(ctx: ToolContext, args: ByAddressArgs) -> ToolResult:
    with refusing():
        contact = await resolve_contact_by_email(args.email, ctx.scope)
    if contact is None:
        return ToolResult(
            content=as_json({"contact": None}),
            sentence=f"Looked for {args.email} in your contacts",
        )
    return ToolResult(
        content=as_json(_detail(contact)), sentence=f"Looked for {args.email} in your contacts",
        chips=[contact_chip(contact)],
    )


# --- Changing ---------------------------------------------------------------


class EmailArg(BaseModel):
    email: str
    type: str | None = Field(default=None, description="home, work, ...")


class PhoneArg(BaseModel):
    number: str
    type: str | None = Field(default=None, description="cell, home, work, ...")


class AddressArg(BaseModel):
    text: str = Field(description="The address, lines separated by newlines")
    label: str | None = Field(default=None, description="home, work, ...")


class _ContactFields(BaseModel):
    emails: list[EmailArg] | None = None
    organization: str | None = None
    title: str | None = None
    phones: list[PhoneArg] | None = None
    addresses: list[AddressArg] | None = None
    birthday: str | None = Field(default=None, description="YYYY-MM-DD")
    urls: list[str] | None = None
    notes: str | None = None
    categories: list[str] | None = Field(default=None, description="The contact's groups")


class CreateContactArgs(_ContactFields):
    addressbook_id: str
    name: str = Field(min_length=1, description="The display name")


class UpdateContactArgs(_ContactFields):
    contact_id: str
    name: str | None = Field(default=None, description="New display name")


def _io(args: _ContactFields) -> dict[str, Any]:
    """The contact fields of a call as the endpoints take them; unset fields
    stay out so an update leaves them alone."""
    out: dict[str, Any] = {}
    if args.emails is not None:
        out["emails"] = [ContactEmailIO(email=e.email.strip(), type=e.type) for e in args.emails]
    if args.phones is not None:
        out["phones"] = [ContactPhoneIO(number=p.number, type=p.type) for p in args.phones]
    if args.addresses is not None:
        out["addresses"] = [ContactAddressIn(label=a.label, text=a.text) for a in args.addresses]
    for name in ("organization", "title", "birthday", "urls", "notes", "categories"):
        if getattr(args, name) is not None:
            out[name] = getattr(args, name)
    return out


async def _writable_book(ctx: ToolContext, addressbook_id: str) -> Any:
    with refusing():
        books = await list_addressbooks(ctx.scope)
    book = next((b for b in books if str(b.id) == addressbook_id), None)
    if book is None:
        raise ToolRefusal(NOT_FOUND)
    if book.read_only:
        raise ToolRefusal(f"The address book {book.display_name} is read-only.")
    return book


async def _plan_create(ctx: ToolContext, args: CreateContactArgs) -> Plan:
    book = await _writable_book(ctx, args.addressbook_id)
    warnings: list[ItemWarning] = []
    repo = DavObjectRepository(ctx.db)
    for email in args.emails or []:
        existing = await repo.find_by_email(email.email, ctx.scope)
        if existing is not None:
            warnings.append(ItemWarning(
                text=f"{email.email} already belongs to the contact {existing.summary}.",
            ))
    extra = [e.email for e in args.emails or []]
    return Plan(
        # An address in a contact decides where later mail to that name goes,
        # whether the contact is new or not.
        kind="contact.emails" if extra else "contact.create", warnings=warnings,
        changes=[PlannedChange(
            sentence=f"Add the contact {args.name.strip()}"
            + (f" ({', '.join(extra)})" if extra else "")
            + f" to the address book {book.display_name}",
        )],
    )


async def _run_create(ctx: ToolContext, args: CreateContactArgs, guard: Guard) -> ToolResult:
    try:
        await _writable_book(ctx, args.addressbook_id)
        with refusing():
            fields = {"emails": [], **_io(args)}
            made = await create_contact(
                ContactCreateRequest(
                    addressbook_id=parse_id(args.addressbook_id, "addressbook_id"),
                    summary=args.name.strip(), **fields,
                ),
                ctx.scope,
            )
    except ToolRefusal as exc:
        return refused_change(f"Could not add the contact {args.name.strip()}", "contact", exc)
    return ToolResult(
        content=as_json(_detail(made)),
        receipts=[ReceiptDraft(
            f"Added the contact {made.summary} to {made.addressbook_name}", "contact",
            [contact_chip(made)],
            undo={"contact_id": str(made.id), "fingerprint": _fingerprint(made)},
        )],
    )


async def _undo_create(ctx: ToolContext, data: dict[str, Any]) -> bool:
    """Delete a contact the assistant made, while nothing has touched it."""
    try:
        contact = await _contact(ctx, data["contact_id"])
        if _fingerprint(contact) != data["fingerprint"]:
            return False
        with refusing():
            await delete_contact(contact.id, ctx.scope)
    except ToolRefusal:
        return False
    return True


# An address's parts, which its `text` already shows joined.
_ADDRESS_PARTS = frozenset({"street", "postal_code", "city", "region", "country"})


def _lines(contact: ContactResponse, field: str) -> str | None:
    value = getattr(contact, field)
    if isinstance(value, list):
        value = "; ".join(
            str(v) if isinstance(v, str)
            else " ".join(str(x) for x in v.model_dump(exclude=_ADDRESS_PARTS).values() if x)
            for v in value
        )
    return value or None


_LABELS = {
    "summary": "Name", "emails": "Emails", "phones": "Phones", "addresses": "Addresses",
    "organization": "Organization", "title": "Job title", "birthday": "Birthday",
    "urls": "Websites", "notes": "Notes", "categories": "Groups",
}


def _after(request: ContactUpdateRequest, field: str) -> str | None:
    probe = ContactResponse.model_construct(**{field: getattr(request, field)})
    return _lines(probe, field)


def _changes(contact: ContactResponse, request: ContactUpdateRequest) -> list[FieldChange]:
    out = []
    for field in request.model_fields_set:
        if field not in _LABELS:
            continue
        before, after = _lines(contact, field), _after(request, field)
        if before != after:
            out.append(FieldChange(label=_LABELS[field], before=before, after=after))
    return out


def _addresses(emails: list[ContactEmailIO]) -> set[str]:
    """A contact's email addresses, compared case-insensitively."""
    return {e.email.strip().lower() for e in emails}


def _update_request(args: UpdateContactArgs) -> ContactUpdateRequest:
    fields = _io(args)
    if args.name is not None:
        fields["summary"] = args.name.strip()
    return ContactUpdateRequest(**fields)


async def _plan_update(ctx: ToolContext, args: UpdateContactArgs) -> Plan:
    contact = await _contact(ctx, args.contact_id)
    if contact.read_only:
        raise ToolRefusal(f"The address book {contact.addressbook_name} is read-only.")
    request = _update_request(args)
    changes = _changes(contact, request)
    if not changes:
        raise ToolRefusal("Nothing would change.")
    readdressed = args.emails is not None and _addresses(contact.emails) != _addresses(
        request.emails or [],
    )
    return Plan(
        kind="contact.emails" if readdressed else "contact.update",
        changes=[PlannedChange(
            sentence=f"Change the contact {contact.summary}", chips=[contact_chip(contact)],
            changes=changes,
        )],
        guard={"fingerprint": _fingerprint(contact)},
    )


async def _run_update(ctx: ToolContext, args: UpdateContactArgs, guard: Guard) -> ToolResult:
    try:
        contact = await _contact(ctx, args.contact_id)
        if guard and guard.get("fingerprint") != _fingerprint(contact):
            raise ToolRefusal("The contact was changed meanwhile, so it was left as it is.")
        changed = _changes(contact, _update_request(args))
        with refusing():
            updated = await update_contact(contact.id, _update_request(args), ctx.scope)
    except ToolRefusal as exc:
        return refused_change("Could not change the contact", "contact", exc)
    return ToolResult(
        content=as_json(_detail(updated)),
        receipts=[ReceiptDraft(
            f"Changed the contact {updated.summary}: "
            + ", ".join(c.label.lower() for c in changed),
            "contact", [contact_chip(updated)],
            undo={"contact_id": str(updated.id), "fingerprint": _fingerprint(updated),
                  "restore": _restore(contact, _update_request(args))},
        )],
    )


def _restore(contact: ContactResponse, request: ContactUpdateRequest) -> dict[str, Any]:
    """The fields an update replaces, as they were, in the form an update
    takes them back with: a field that was empty is cleared with ""."""
    before = contact.model_dump(mode="json")
    return {
        field: "" if before[field] is None else before[field]
        for field in request.model_fields_set if field in _LABELS
    }


async def _undo_update(ctx: ToolContext, data: dict[str, Any]) -> bool:
    """Put back the fields a change replaced, while nothing else has touched
    the contact since."""
    try:
        contact = await _contact(ctx, data["contact_id"])
        if _fingerprint(contact) != data["fingerprint"]:
            return False
        with refusing():
            await update_contact(
                contact.id, ContactUpdateRequest.model_validate(data["restore"]), ctx.scope,
            )
    except ToolRefusal:
        return False
    return True


async def _plan_delete(ctx: ToolContext, args: ContactIdArgs) -> Plan:
    contact = await _contact(ctx, args.contact_id)
    if contact.read_only:
        raise ToolRefusal(f"The address book {contact.addressbook_name} is read-only.")
    return Plan(
        kind="contact.delete",
        changes=[PlannedChange(
            sentence=f"Delete the contact {contact.summary} from {contact.addressbook_name}",
            chips=[contact_chip(contact)],
        )],
        guard={"fingerprint": _fingerprint(contact)},
    )


async def _run_delete(ctx: ToolContext, args: ContactIdArgs, guard: Guard) -> ToolResult:
    try:
        contact = await _contact(ctx, args.contact_id)
        if guard and guard.get("fingerprint") != _fingerprint(contact):
            raise ToolRefusal("The contact was changed meanwhile, so it was left as it is.")
        with refusing():
            await delete_contact(contact.id, ctx.scope)
    except ToolRefusal as exc:
        return refused_change("Could not delete the contact", "delete", exc)
    return ToolResult(
        content=as_json({"deleted": True}),
        receipts=[ReceiptDraft(f"Deleted the contact {contact.summary}", "delete")],
    )


TOOLS: list[ToolSpec] = [
    ToolSpec(
        "list_address_books", "The person's address books with their ids.", NoArgs,
        guarded(_list_addressbooks), starting=lambda a: "Looking at your address books",
        own_data=True,
    ),
    ToolSpec(
        "search_contacts",
        "Find people by name or address, one row per address; also people the person has "
        "exchanged mail with who are in no address book (source recent).",
        SearchContactsArgs, guarded(_search_contacts),
        starting=lambda a: f"Looking for {a.query} in your contacts",
    ),
    ToolSpec(
        "list_contacts",
        "Contacts in full, optionally of one address book or group; also finds contacts "
        "without an email address.", ListContactsArgs, guarded(_list_contacts),
        starting=lambda a: "Looking through your contacts",
    ),
    ToolSpec(
        "get_contact",
        "One contact in full. Each address comes with a Maps link; answer where someone "
        "lives with it.", ContactIdArgs, guarded(_get_contact),
        starting=lambda a: "Looking at a contact",
    ),
    ToolSpec(
        "list_contact_groups", "The groups the contacts are in, with ids and sizes.", GroupsArgs,
        guarded(_list_groups), starting=lambda a: "Looking at your contact groups",
    ),
    ToolSpec(
        "find_contact_by_address", "The contact that carries an email address, if any.",
        ByAddressArgs, guarded(_find_by_address),
        starting=lambda a: f"Looking for {a.email} in your contacts",
    ),
    ToolSpec(
        "create_contact",
        "Add a contact. Look the person up first: a birthday for someone who exists is a "
        "change of that contact.", CreateContactArgs, _run_create, plan=_plan_create,
        undo=_undo_create,
    ),
    ToolSpec(
        "update_contact",
        "Change a contact. Each list given (emails, phones, addresses, websites, groups) "
        "replaces the whole list: to add one entry, read the contact and send the full list.",
        UpdateContactArgs, _run_update, plan=_plan_update, undo=_undo_update,
    ),
    ToolSpec(
        "delete_contact", "Delete a contact for good.", ContactIdArgs, _run_delete,
        plan=_plan_delete,
    ),
]

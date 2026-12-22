"""
Reading and building vCard (VCARD) bodies.

The contract's parsed columns on a dav_objects row of kind='addressbook'
are only `summary` (a vCard's FN) and `emails` -- everything else a
contact needs (organization, phones, addresses, birthday, URL, notes) has
to be read out of `data` here, server-side, rather than left to the UI to
parse vCard text itself.

Reading goes through vobject. Writing never re-serializes a card: other
contact apps read the same address book, and a whole-card serializer
reorders properties, rewrites parameters and drops what it does not
understand. An edit replaces only the property lines whose value
actually changed and leaves every other byte of the card as it was
(`apply_contact_fields`).
"""

from __future__ import annotations

import base64
import binascii
import difflib
import re
import uuid
import zlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Literal, TypeVar

import vobject


@dataclass
class ContactEmail:
    email: str
    type: str | None = None


@dataclass
class ContactPhone:
    number: str
    type: str | None = None


@dataclass
class ContactName:
    """A card's N property, each part as one string ("" when empty)."""

    given: str = ""
    family: str = ""
    additional: str = ""
    prefix: str = ""
    suffix: str = ""


@dataclass
class ContactAddress:
    """One ADR property. Read, every part is filled ("" when empty) and
    `text` is the parts joined for display. Written, an address whose
    parts are all None is the free-text form: `text` becomes the street."""

    label: str | None
    text: str = ""
    street: str | None = None
    postal_code: str | None = None
    city: str | None = None
    region: str | None = None
    country: str | None = None

    @property
    def structured(self) -> bool:
        """Whether any part was given, rather than only `text`."""
        return any(
            part is not None
            for part in (self.street, self.postal_code, self.city, self.region, self.country)
        )


@dataclass
class ContactPhoto:
    """`kind="embedded"` means `url` is a self-contained `data:` URI --
    already in the mirror, safe to render with no network request.
    `kind="url"` means `url` is a third party's address; a caller must
    run it through the same remote-content allowlist any other remote
    image does before ever putting it in an `<img src>`.

    `version` changes whenever the stored picture does (`_photo_version`)."""

    kind: Literal["embedded", "url"]
    url: str
    version: str = ""


@dataclass
class ParsedContact:
    summary: str
    name: ContactName | None = None
    emails: list[ContactEmail] = field(default_factory=list)
    organization: str | None = None
    title: str | None = None
    phones: list[ContactPhone] = field(default_factory=list)
    addresses: list[ContactAddress] = field(default_factory=list)
    birthday: str | None = None
    urls: list[str] = field(default_factory=list)
    notes: str | None = None
    categories: list[str] = field(default_factory=list)
    photo: ContactPhoto | None = None


def _type_param(line: object) -> str | None:
    types = getattr(line, "type_param", None)
    if not types:
        return None
    # vobject hands back a single string for one TYPE, a list for several
    # -- the UI only renders one badge per entry, so the first is enough.
    if isinstance(types, list):
        return str(types[0]) if types else None
    return str(types)


def _unfold_lines(data: str) -> list[str]:
    """RFC 6350 line unfolding: a physical line starting with a single
    SPACE or TAB continues the previous one. Continuations are collected
    and joined in one go rather than appended one at a time -- a folded
    embedded photo runs to hundreds of physical lines, and appending to
    the growing line copies it again on every one of them."""
    lines: list[str] = []
    pending: list[str] = []
    for raw in data.replace("\r\n", "\n").split("\n"):
        if raw.startswith((" ", "\t")) and lines:
            pending.append(raw[1:])
            continue
        if pending:
            lines[-1] += "".join(pending)
            pending.clear()
        lines.append(raw)
    if pending:
        lines[-1] += "".join(pending)
    return lines


def _split_unquoted(text: str, separator: str, maxsplit: int = -1) -> list[str]:
    """`text` split on `separator` wherever it is outside a double-quoted
    parameter value (`LABEL="Street 1; Berlin"`)."""
    parts: list[str] = []
    start = 0
    quoted = False
    for index, char in enumerate(text):
        if maxsplit == len(parts):
            # The rest is never scanned: after a property's name and
            # parameters comes its value, which can be a whole photo.
            break
        if char == '"':
            quoted = not quoted
        elif char == separator and not quoted:
            parts.append(text[start:index])
            start = index + 1
    parts.append(text[start:])
    return parts


def _split_head(line: str) -> tuple[str | None, str, list[str], str] | None:
    """One unfolded content line as (group, NAME, raw params, raw value),
    or None for a line that is not a property."""
    colon = line.find(":")
    if colon == -1:
        return None
    if '"' in line[:colon]:
        split = _split_unquoted(line, ":", maxsplit=1)
        if len(split) != 2:
            return None
        head, value = split
    else:
        head, value = line[:colon], line[colon + 1:]
    parts = _split_unquoted(head, ";")
    group, _, name = parts[0].rpartition(".")
    return group or None, name.upper(), parts[1:], value


def _split_content_line(line: str) -> tuple[str, dict[str, str], str] | None:
    """A best-effort split of one unfolded vCard content line into
    (name, params, value) -- not a general vCard parser, only precise
    enough to read PHOTO ourselves. See `_extract_photo` for why."""
    split = _split_head(line)
    if split is None:
        return None
    _group, name, raw_params, value = split
    params: dict[str, str] = {}
    for part in raw_params:
        key, _, val = part.partition("=")
        params[key.upper()] = val
    return name, params, value


def _without_photo(data: str) -> str:
    """The card with its PHOTO property and every folded continuation of
    it removed. An embedded photo is the overwhelming majority of a
    card's bytes -- a 40 KB image is a ~55 KB base64 line on a card whose
    remaining properties are a few hundred bytes -- and a general vCard
    parser spends its time proportional to what it is handed. Nothing
    reads PHOTO through that parser (`_extract_photo` and `detect_photo`
    both read the raw text themselves), so removing it first costs
    nothing and is what keeps parsing a page of contacts proportional to
    the contacts rather than to their photos."""
    out: list[str] = []
    dropping = False
    for raw in data.replace("\r\n", "\n").split("\n"):
        if raw.startswith((" ", "\t")):
            if not dropping:
                out.append(raw)
            continue
        parsed = _split_content_line(raw)
        dropping = parsed is not None and parsed[0] == "PHOTO"
        if not dropping:
            out.append(raw)
    return "\r\n".join(out)


def is_group(data: str) -> bool:
    """Whether a vCard's own KIND property names it a group rather than
    a person -- Nextcloud writes one such record per address-book group,
    indistinguishable from an ordinary contact by any property PostIMAP
    parses (its `summary`/`emails` columns come from FN/EMAIL exactly the
    same way for both). No support for what a group's members are; only
    for not presenting one as a person with no address."""
    for line in _unfold_lines(data):
        parsed = _split_content_line(line)
        if parsed is None:
            continue
        name, _params, value = parsed
        if name == "KIND":
            return value.strip().lower() == "group"
    return False


_MIME_BY_TYPE_PARAM = {
    "JPEG": "image/jpeg", "JPG": "image/jpeg", "PNG": "image/png",
    "GIF": "image/gif", "WEBP": "image/webp",
}


def _sniff_mime(raw: bytes) -> str:
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return "application/octet-stream"


def _extract_photo(data: str) -> ContactPhoto | None:
    """Read PHOTO directly off the raw vCard text rather than through
    vobject's own value transform. vobject's default TEXT-value decoding
    treats an unencoded value as a comma-separated list and keeps only
    the first field -- harmless for a v3.0 ENCODING=b photo (no comma
    appears before base64 decoding), but it silently truncates the
    common v4.0 `PHOTO:data:image/jpeg;base64,<payload>` shape at its
    own comma, discarding the entire payload."""
    for line in _unfold_lines(data):
        parsed = _split_content_line(line)
        if parsed is None:
            continue
        name, params, value = parsed
        if name != "PHOTO":
            continue
        value = value.strip()
        if not value:
            return None
        encoding = params.get("ENCODING", "").lower()
        if encoding in ("b", "base64") or "BASE64" in params:
            try:
                raw_bytes = base64.b64decode("".join(value.split()))
            except (ValueError, binascii.Error):
                return None
            mime = _MIME_BY_TYPE_PARAM.get(params.get("TYPE", "").upper()) or _sniff_mime(raw_bytes)
            encoded = base64.b64encode(raw_bytes).decode("ascii")
            return ContactPhoto(
                kind="embedded", url=f"data:{mime};base64,{encoded}",
                version=_photo_version(value),
            )
        if value.startswith("data:"):
            return ContactPhoto(kind="embedded", url=value, version=_photo_version(value))
        return ContactPhoto(kind="url", url=value, version=_photo_version(value))
    return None


def _photo_version(value: str) -> str:
    """A short digest of a PHOTO value as stored -- different for any
    other picture, the same however often the card is read. The photo
    index computes it for every photo of an address book, so it is a
    checksum with the length rather than a cryptographic digest."""
    return f"{len(value):x}-{zlib.crc32(value.encode()):08x}"


def detect_photo(data: str) -> ContactPhoto | None:
    """Whether a card carries a photo and where it comes from, with no
    byte-level work at all -- unlike `_extract_photo`, this never
    base64-decodes or re-encodes anything, so its cost is proportional
    to the vCard's own text rather than to its photo. Every reader that
    only needs to know a photo exists and where to fetch it -- a list
    row, the sender-photo index, an autocomplete hit -- uses this;
    `extract_photo_bytes()` below is the one place actual bytes are
    produced, for one contact at a time, on request."""
    for line in _unfold_lines(data):
        parsed = _split_content_line(line)
        if parsed is None:
            continue
        name, params, value = parsed
        if name != "PHOTO":
            continue
        value = value.strip()
        if not value:
            return None
        encoding = params.get("ENCODING", "").lower()
        if encoding in ("b", "base64") or "BASE64" in params or value.startswith("data:"):
            return ContactPhoto(kind="embedded", url="", version=_photo_version(value))
        return ContactPhoto(kind="url", url=value, version=_photo_version(value))
    return None


def detect_emails(data: str) -> list[str]:
    """Every address a card carries, read straight off its own text with
    no general parse -- the same shape as `detect_photo` above. What the
    `emails` column already holds for any card PostIMAP has parsed; this
    is for one it has not yet, which is every card between this
    application creating it and the round trip coming back."""
    found: list[str] = []
    for line in _unfold_lines(data):
        parsed = _split_content_line(line)
        if parsed is None:
            continue
        name, _params, value = parsed
        if name == "EMAIL" and value.strip():
            found.append(value.strip())
    return found


def detect_categories(data: str) -> list[str]:
    """A card's own CATEGORIES, read straight off its text with no
    general parse -- the same shape as `detect_photo` above. An address
    book groups people two ways: this is the per-card way, a group card
    (`is_group`, `detect_group_members`) is the other, and a real address
    book uses both. A card can legally carry more than one CATEGORIES
    line; every value from every one of them is returned, comma-split and
    trimmed the way `parse_contact`'s own vobject-based read already
    treats a single one."""
    found: list[str] = []
    for line in _unfold_lines(data):
        parsed = _split_content_line(line)
        if parsed is None:
            continue
        name, _params, value = parsed
        if name != "CATEGORIES":
            continue
        found.extend(v.strip() for v in value.split(",") if v.strip())
    return found


def detect_group_members(data: str) -> list[str]:
    """A group card's own members, as the UIDs of the contacts it lists --
    RFC 6350's `MEMBER` and Nextcloud's pre-standard
    `X-ADDRESSBOOKSERVER-MEMBER`, both written `urn:uuid:<uid>`. A member
    referenced by any other scheme (`mailto:`, a bare external id) cannot
    be resolved to a contact in this mirror and is skipped rather than
    guessed at."""
    members: list[str] = []
    for line in _unfold_lines(data):
        parsed = _split_content_line(line)
        if parsed is None:
            continue
        name, _params, value = parsed
        if name not in ("MEMBER", "X-ADDRESSBOOKSERVER-MEMBER"):
            continue
        value = value.strip()
        if value.lower().startswith("urn:uuid:"):
            members.append(value[len("urn:uuid:"):])
    return members


_DATA_URL_RE = re.compile(r"^data:([\w.+-]+/[\w.+-]+)?;base64,(.*)$", re.DOTALL)


# The full MIME strings _MIME_BY_TYPE_PARAM already maps a vCard TYPE
# param onto -- reused here so a data: URL's own declared type is checked
# against the identical allowlist rather than trusted outright. A data:
# URL's type is plain text the URL's own author wrote, and this function
# feeds it straight to GET /contacts/:id/photo's Content-Type with no
# Content-Disposition -- an attacker-controlled vCard could otherwise
# have this application serve arbitrary HTML or SVG from its own origin.
_ALLOWED_PHOTO_MIME_TYPES = frozenset(_MIME_BY_TYPE_PARAM.values())


def decode_photo_data_url(data_url: str) -> tuple[str, bytes]:
    """The inverse of `_extract_photo`'s embedded case -- what the editor's
    file picker hands back after reading a chosen image as a data URL.

    The declared type is trusted only when it is one of the four this
    module otherwise ever produces; anything else falls back to sniffing
    the actual bytes, the same fallback the embedded-photo branches
    already use for a TYPE param outside that set.
    """
    match = _DATA_URL_RE.match(data_url.strip())
    if not match:
        raise ValueError("Photo must be a base64 data URL")
    raw = base64.b64decode(match.group(2))
    declared = (match.group(1) or "").lower()
    mime = declared if declared in _ALLOWED_PHOTO_MIME_TYPES else _sniff_mime(raw)
    return mime, raw


def extract_photo_bytes(data: str) -> tuple[str, bytes] | None:
    """The real, one-shot decode of an embedded PHOTO -- what
    `GET /contacts/:id/photo` streams. Reads the raw vCard text
    directly rather than going through `_extract_photo`'s re-encoded
    `data:` URI and decoding that a second time; `None` for a card with
    no photo, a third-party `kind="url"` photo (nothing to stream), or
    a stored value that will not decode."""
    for line in _unfold_lines(data):
        parsed = _split_content_line(line)
        if parsed is None:
            continue
        name, params, value = parsed
        if name != "PHOTO":
            continue
        value = value.strip()
        if not value:
            return None
        encoding = params.get("ENCODING", "").lower()
        if encoding in ("b", "base64") or "BASE64" in params:
            try:
                raw_bytes = base64.b64decode("".join(value.split()))
            except (ValueError, binascii.Error):
                return None
            mime = _MIME_BY_TYPE_PARAM.get(params.get("TYPE", "").upper()) or _sniff_mime(raw_bytes)
            return mime, raw_bytes
        if value.startswith("data:"):
            try:
                return decode_photo_data_url(value)
            except ValueError:
                return None
        return None  # a bare third-party URL has no bytes to stream
    return None


# --- Reading ----------------------------------------------------------------


def _part(value: object, joiner: str = ", ") -> str:
    """One part of a structured value as one string -- vobject hands back
    a list where a part holds several values (vCard 4.0's commas)."""
    if value is None:
        return ""
    if isinstance(value, list):
        return joiner.join(str(item).strip() for item in value if str(item).strip())
    return str(value)


def _name_of(value: object) -> ContactName:
    """vobject's Name as a ContactName."""
    return ContactName(
        given=_part(getattr(value, "given", None), " "),
        family=_part(getattr(value, "family", None), " "),
        additional=_part(getattr(value, "additional", None), " "),
        prefix=_part(getattr(value, "prefix", None), " "),
        suffix=_part(getattr(value, "suffix", None), " "),
    )


def _address_of(line: object) -> ContactAddress:
    """vobject's ADR line as a ContactAddress, `text` being its parts
    joined for display: street, city, region, postal code, country."""
    value = getattr(line, "value", None)
    street = _part(getattr(value, "street", None))
    city = _part(getattr(value, "city", None))
    region = _part(getattr(value, "region", None))
    postal_code = _part(getattr(value, "code", None))
    country = _part(getattr(value, "country", None))
    return ContactAddress(
        label=_type_param(line),
        text=", ".join(p for p in (street, city, region, postal_code, country) if p),
        street=street, postal_code=postal_code, city=city, region=region, country=country,
    )


def display_name(name: ContactName) -> str:
    """The name a card shows when it has no FN of its own: prefix, given,
    additional, family and suffix joined by spaces."""
    parts = (name.prefix, name.given, name.additional, name.family, name.suffix)
    return " ".join(part for part in parts if part)


def parse_contact(data: str, *, decode_photo: bool = True) -> ParsedContact:
    """Parse a whole VCARD body into its structured fields.

    `decode_photo=False` skips the base64 round-trip an embedded photo
    would otherwise cost and reports only its presence and kind (see
    `detect_photo()`) -- every caller that renders many contacts at once
    (a list page, the sender-photo index, an autocomplete hit) passes
    this, since none of them needs the bytes themselves; a single
    contact's own detail view can afford the real ones."""
    card = vobject.readOne(_without_photo(data))

    summary = str(card.fn.value) if hasattr(card, "fn") else ""
    name = _name_of(card.n.value) if hasattr(card, "n") else None

    emails = [
        ContactEmail(email=str(line.value).strip(), type=_type_param(line))
        for line in getattr(card, "email_list", [])
    ]

    organization = None
    if hasattr(card, "org"):
        org_value = card.org.value
        organization = ", ".join(org_value) if isinstance(org_value, list) else str(org_value)

    title = str(card.title.value) if hasattr(card, "title") else None

    phones = [
        ContactPhone(number=str(line.value), type=_type_param(line))
        for line in getattr(card, "tel_list", [])
    ]

    addresses = [_address_of(line) for line in getattr(card, "adr_list", [])]

    birthday = None
    if hasattr(card, "bday"):
        bday_value = card.bday.value
        birthday = str(bday_value.date() if hasattr(bday_value, "date") else bday_value)

    urls = [str(line.value) for line in getattr(card, "url_list", [])]
    # A card may carry several NOTE lines; the one notes field shows them all.
    note_lines = getattr(card, "note_list", [])
    notes = "\n\n".join(str(line.value) for line in note_lines) if note_lines else None

    categories: list[str] = []
    if hasattr(card, "categories"):
        cat_value = card.categories.value
        categories = list(cat_value) if isinstance(cat_value, list) else [str(cat_value)]

    photo = _extract_photo(data) if decode_photo else detect_photo(data)

    return ParsedContact(
        summary=summary, name=name, emails=emails, organization=organization, title=title,
        phones=phones, addresses=addresses, birthday=birthday, urls=urls, notes=notes,
        categories=categories, photo=photo,
    )


# --- Writing ----------------------------------------------------------------


@dataclass
class _Prop:
    """One property of a card as stored: its physical lines exactly as
    they are, and the unfolded line split into its parts (`name` is ""
    for a line that is not a property, such as the empty one after the
    last line break)."""

    lines: list[str]
    group: str | None = None
    name: str = ""
    params: list[str] = field(default_factory=list)
    value: str = ""


def _props(data: str) -> tuple[list[_Prop], str]:
    """A card as its properties in order, plus the line break it uses."""
    newline = "\r\n" if "\r\n" in data else "\n"
    props: list[_Prop] = []
    for raw in data.replace("\r\n", "\n").split("\n"):
        if raw.startswith((" ", "\t")) and props:
            props[-1].lines.append(raw)
            continue
        props.append(_Prop(lines=[raw]))
    for prop in props:
        split = _split_head(prop.lines[0] + "".join(line[1:] for line in prop.lines[1:]))
        if split is not None:
            prop.group, prop.name, prop.params, prop.value = split
    return props, newline


def _fold(line: str) -> list[str]:
    """RFC 6350 folding: at most 75 octets per physical line, never
    splitting a UTF-8 character; a continuation starts with one space."""
    lines: list[str] = []
    current: list[str] = []
    size = 0
    for char in line:
        width = len(char.encode())
        if size + width > 75:
            lines.append("".join(current))
            current, size = [" "], 1
        current.append(char)
        size += width
    lines.append("".join(current))
    return lines


def _escape(text: str) -> str:
    """A TEXT value or part as written: backslash, line break, comma and
    semicolon escaped."""
    return (
        text.replace("\\", "\\\\").replace("\r\n", "\n").replace("\r", "\n")
        .replace("\n", "\\n").replace(",", "\\,").replace(";", "\\;")
    )


def _split_parts(value: str) -> list[str]:
    """A structured value's parts as stored (still escaped), split on
    every semicolon that is not escaped."""
    parts: list[str] = []
    current: list[str] = []
    escaped = False
    for char in value:
        if escaped:
            current.append(char)
            escaped = False
        elif char == "\\":
            current.append(char)
            escaped = True
        elif char == ";":
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    parts.append("".join(current))
    return parts


def _param_value(text: str) -> str:
    """A parameter value as written, quoted where it holds a separator."""
    cleaned = text.replace('"', "")
    return f'"{cleaned}"' if any(c in cleaned for c in ",;:") else cleaned


def _param_key(param: str) -> str:
    """A parameter's name; a vCard 2.1 bare parameter (`TEL;CELL`) is a type."""
    key, separator, _ = param.partition("=")
    return key.upper() if separator else "TYPE"


# Parameters describing how the old value was encoded; a rewritten value
# is plain text, so they would misdescribe it.
_ENCODING_PARAMS = frozenset({"VALUE", "ENCODING", "CHARSET"})


def _render(
    name: str, value: str, *, base: _Prop | None = None, keep_type: bool = True,
    label: str | None = None, drop: frozenset[str] = frozenset(),
) -> _Prop:
    """A new property line, taking the group and parameters of `base`, the
    line it replaces -- so a label another app attached by group
    (`item1.X-ABLabel`) still names it. With `keep_type` false the TYPE
    parameters are replaced by `label`."""
    dropped = _ENCODING_PARAMS | drop | (frozenset() if keep_type else frozenset({"TYPE"}))
    params = [p for p in base.params if _param_key(p) not in dropped] if base else []
    if not keep_type and label:
        params.append(f"TYPE={_param_value(label)}")
    group = base.group if base else None
    head = ";".join([f"{group}.{name}" if group else name, *params])
    return _Prop(
        lines=_fold(f"{head}:{value}"), group=group, name=name, params=params, value=value,
    )


def _splice(props: list[_Prop], name: str, items: list[_Prop]) -> list[_Prop]:
    """Every property called `name` replaced by `items`, laid into the
    places the old ones held in order; items beyond those places follow
    the last of them, and a card with none gets them before END:VCARD."""
    slots = [index for index, prop in enumerate(props) if prop.name == name]
    if not slots:
        ends = [index for index, prop in enumerate(props) if prop.name == "END"]
        end = ends[-1] if ends else len(props)
        return props[:end] + items + props[end:]
    out: list[_Prop] = []
    pending = list(items)
    for index, prop in enumerate(props):
        if prop.name != name:
            out.append(prop)
        elif index == slots[-1]:
            out.extend(pending)
            pending = []
        elif pending:
            out.append(pending.pop(0))
    return out


_T = TypeVar("_T")

# How alike an entry's value must read to a stored one (difflib's ratio)
# to count as an edit of it wherever it sits in the list.
_RESEMBLANCE = 0.7

# Lines that only describe the grouped property beside them: Apple's and
# DAVx5's custom label and Apple's address format.
_LABEL = "X-ABLABEL"
_COMPANIONS = frozenset({_LABEL, "X-ABADR"})


def _pair_entries(
    known: Sequence[_T | None], wanted: Sequence[_T], same: Callable[[_T, _T], bool],
    text: Callable[[_T], str], kind: Callable[[_T], str | None],
) -> dict[int, int]:
    """Which stored entry each wanted one is (wanted index -> stored index);
    a stored entry no wanted one is has been removed, a wanted one with no
    stored entry is new.

    A client sends the whole list without ids, so this is decided by what
    the entries say. First an entry equal to a stored one, then one whose
    value (`text`) closely resembles a stored one -- the nearest in the
    list, and of the same type (`kind`), winning a tie -- wherever either
    moved to. What is left pairs up by position: between the same two
    entries paired so far, in order, so an entry added where another was
    removed elsewhere in the list takes nothing of the removed one's."""
    pairs: dict[int, int] = {}
    candidates: list[tuple[float, bool, int, int, int]] = []
    for stored, was in enumerate(known):
        if was is None:
            continue
        for index, entry in enumerate(wanted):
            if same(was, entry):
                score = 2.0
            else:
                score = difflib.SequenceMatcher(None, text(was), text(entry)).ratio()
                if score < _RESEMBLANCE:
                    continue
            distance = abs(stored - index)
            candidates.append((-score, kind(was) != kind(entry), distance, stored, index))
    taken: set[int] = set()
    for *_, stored, index in sorted(candidates):
        if stored not in taken and index not in pairs:
            pairs[index] = stored
            taken.add(stored)

    def gap(position: int, anchors: list[int]) -> int:
        """How many paired entries come before `position` on its side."""
        return sum(anchor < position for anchor in anchors)

    stored_anchors, wanted_anchors = list(pairs.values()), list(pairs)
    left = [s for s in range(len(known)) if s not in taken]
    for index in range(len(wanted)):
        if index in pairs:
            continue
        here = gap(index, wanted_anchors)
        place = next((s for s in left if gap(s, stored_anchors) == here), None)
        if place is not None:
            pairs[index] = place
            left.remove(place)
    return pairs


def _types(prop: _Prop) -> list[str]:
    """A property's TYPE parameters as written."""
    return [param for param in prop.params if _param_key(param) == "TYPE"]


def _edit_list(
    props: list[_Prop], name: str, current: Sequence[_T], wanted: Sequence[_T],
    same: Callable[[_T, _T], bool], render: Callable[[_T, _Prop | None, _T | None], _Prop],
    text: Callable[[_T], str], kind: Callable[[_T], str | None],
) -> list[_Prop]:
    """Replace a repeated property (EMAIL, TEL, ADR, URL) by `wanted`.

    `current` is what the card's lines of `name` read as, in order. Each
    wanted entry is paired with the stored line it is (`_pair_entries`):
    one the card already holds keeps that line untouched, a changed one
    is rendered over it (`render(entry, that line, what it read as)`), a
    new one is rendered fresh. When the card's lines and `current` do not
    line up one to one, nothing is known of the stored lines and they
    pair by position alone.

    A label line tied by group to a removed line goes with it, and a
    custom label goes from a line whose type was changed, since phones
    show that label in place of the type."""
    existing = [prop for prop in props if prop.name == name]
    known: list[_T | None] = (
        list(current) if len(current) == len(existing) else [None] * len(existing)
    )
    pairs = _pair_entries(known, wanted, same, text, kind)
    items: list[_Prop] = []
    unlabel: set[str] = set()
    for index, entry in enumerate(wanted):
        stored = pairs.get(index)
        if stored is None:
            items.append(render(entry, None, None))
            continue
        base, was = existing[stored], known[stored]
        if was is not None and same(was, entry):
            items.append(base)
            continue
        item = render(entry, base, was)
        if base.group and _types(item) != _types(base):
            unlabel.add(base.group.casefold())
        items.append(item)
    edited = _splice(props, name, items)
    paired = set(pairs.values())
    used = {prop.group.casefold() for prop in edited if prop.group and prop.name not in _COMPANIONS}
    removed = {
        base.group.casefold() for stored, base in enumerate(existing)
        if base.group and stored not in paired
    } - used

    def dropped(prop: _Prop) -> bool:
        group = (prop.group or "").casefold()
        return (group in removed and prop.name in _COMPANIONS) or (
            group in unlabel and prop.name == _LABEL
        )

    return [prop for prop in edited if not dropped(prop)]


def _set_single(props: list[_Prop], name: str, value: str) -> list[_Prop]:
    """A property held once (FN, N, ORG, ...) set to an already-escaped
    value over its first stored line; "" removes every line of it."""
    if not value:
        return _splice(props, name, [])
    for index, prop in enumerate(props):
        if prop.name == name:
            return [*props[:index], _render(name, value, base=prop), *props[index + 1:]]
    return _splice(props, name, [_render(name, value)])


def _photo_prop(photo_data_url: str, version: str) -> _Prop:
    """PHOTO as the card's own vCard version writes an embedded picture:
    a `data:` URI in 4.0, ENCODING=b in 3.0."""
    mime, raw = decode_photo_data_url(photo_data_url)
    encoded = base64.b64encode(raw).decode("ascii")
    if version.startswith("4"):
        return _render("PHOTO", f"data:{mime};base64,{encoded}")
    subtype = mime.split("/", 1)[-1].upper()
    head = f"PHOTO;ENCODING=b;TYPE={subtype}" if subtype else "PHOTO;ENCODING=b"
    return _Prop(lines=_fold(f"{head}:{encoded}"), name="PHOTO", value=encoded)


def _same_address(was: ContactAddress, wanted: ContactAddress) -> bool:
    """Whether an address sent is the one stored: its parts when it was
    sent with parts, else its free text; the label either way."""
    if was.label != wanted.label:
        return False
    if wanted.structured:
        return (was.street, was.postal_code, was.city, was.region, was.country) == (
            wanted.street or "", wanted.postal_code or "", wanted.city or "",
            wanted.region or "", wanted.country or "",
        )
    return was.text == wanted.text


def _phone_digits(phone: ContactPhone) -> str:
    """A number's digits, which is what two spellings of it share."""
    return "".join(char for char in phone.number if char.isdigit()) or phone.number


def _address_text(address: ContactAddress) -> str:
    """An address as one string, the same whether read or sent with parts."""
    if not address.structured:
        return address.text
    parts = (address.street, address.city, address.region, address.postal_code, address.country)
    return ", ".join(part for part in parts if part)


def _address_value(wanted: ContactAddress, base: _Prop | None) -> str:
    """An ADR value: post office box, extended address, street, city,
    region, postal code, country. Sent with parts, the first two -- which
    nothing here shows -- are kept from the line it replaces; free text
    alone becomes the street."""
    if not wanted.structured:
        return f";;{_escape(wanted.text)};;;;"
    stored = _split_parts(base.value) if base else []
    kept = [stored[i] if i < len(stored) else "" for i in (0, 1)]
    parts = (wanted.street, wanted.city, wanted.region, wanted.postal_code, wanted.country)
    return ";".join([*kept, *(_escape(part or "") for part in parts)])


def build_contact(
    *,
    summary: str | None,
    emails: list[ContactEmail],
    name: ContactName | None = None,
    organization: str | None = None,
    title: str | None = None,
    phones: list[ContactPhone] | None = None,
    addresses: list[ContactAddress] | None = None,
    birthday: str | None = None,
    urls: list[str] | None = None,
    notes: str | None = None,
    categories: list[str] | None = None,
    photo_data_url: str | None = None,
) -> str:
    """Build a fresh vCard 3.0 body with a new UID.

    FN is `summary`, else the name's display form, else the company, else
    the first address; ValueError when there is none of them. N is the
    name when given; a contact given only `summary` carries it whole as
    the family name, since splitting one string would be a guess."""
    shown = (
        summary or (display_name(name) if name else "") or organization
        or (emails[0].email if emails else "")
    )
    if not shown:
        raise ValueError("A contact needs a name, a company or an email address")
    if name is None:
        name = ContactName(family=summary) if summary else ContactName()
    card = f"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:{uuid.uuid4()}\r\nEND:VCARD\r\n"
    return apply_contact_fields(
        card, summary=shown, name=name, emails=emails, organization=organization,
        title=title, phones=phones, addresses=addresses, birthday=birthday, urls=urls,
        notes=notes, categories=categories, photo_data_url=photo_data_url,
    )


def apply_contact_fields(
    data: str,
    *,
    summary: str | None = None,
    name: ContactName | None = None,
    emails: list[ContactEmail] | None = None,
    organization: str | None = None,
    title: str | None = None,
    phones: list[ContactPhone] | None = None,
    addresses: list[ContactAddress] | None = None,
    birthday: str | None = None,
    urls: list[str] | None = None,
    notes: str | None = None,
    categories: list[str] | None = None,
    photo_data_url: str | None = None,
) -> str:
    """
    Edit an existing VCARD in place. Every field given is a full
    replacement of that property (the UI sends the complete list, e.g.
    every email, not a delta); fields left as None are untouched; "" or
    [] clears.

    Only lines whose value changes are written: a field sent back as the
    card already holds it, or an entry of a list that is still in it,
    keeps its stored line byte for byte, and so does every property this
    application does not model (UID, X- properties, grouped labels). A
    rewritten line keeps its group and parameters, except the encoding
    ones and, where the label changed, TYPE.

    `name` given without `summary` sets FN to the name's display form.
    `summary` given without `name` also rewrites N when N holds the whole
    old FN as its family name (the one-string shape), so the two never
    disagree; a structured N is left alone.
    """
    props, newline = _props(data)
    current = parse_contact(data, decode_photo=False)
    version = next((prop.value.strip() for prop in props if prop.name == "VERSION"), "3.0")

    if name is not None and summary is None:
        summary = display_name(name) or None
    if summary is not None and name is None and current.name == ContactName(
        family=current.summary,
    ):
        name = ContactName(family=summary)

    if summary is not None and summary != current.summary:
        props = _set_single(props, "FN", _escape(summary))
    if name is not None and name != current.name:
        parts = (name.family, name.given, name.additional, name.prefix, name.suffix)
        props = _set_single(props, "N", ";".join(_escape(part) for part in parts))

    if emails is not None:
        props = _edit_list(
            props, "EMAIL", current.emails, emails, lambda was, wanted: was == wanted,
            lambda wanted, base, was: _render(
                "EMAIL", _escape(wanted.email), base=base, label=wanted.type,
                keep_type=was is not None and was.type == wanted.type,
            ),
            lambda entry: entry.email.casefold(), lambda entry: entry.type,
        )
    if organization is not None and organization != (current.organization or ""):
        props = _set_single(props, "ORG", _escape(organization))
    if title is not None and title != (current.title or ""):
        props = _set_single(props, "TITLE", _escape(title))
    if phones is not None:
        props = _edit_list(
            props, "TEL", current.phones, phones, lambda was, wanted: was == wanted,
            lambda wanted, base, was: _render(
                "TEL", wanted.number, base=base, label=wanted.type,
                keep_type=was is not None and was.type == wanted.type,
            ),
            _phone_digits, lambda entry: entry.type,
        )
    if addresses is not None:
        props = _edit_list(
            props, "ADR", current.addresses, addresses, _same_address,
            lambda wanted, base, was: _render(
                "ADR", _address_value(wanted, base), base=base, label=wanted.label,
                keep_type=was is not None and was.label == wanted.label,
                drop=frozenset({"LABEL"}),
            ),
            _address_text, lambda entry: entry.label,
        )
    if birthday is not None and birthday != (current.birthday or ""):
        props = _set_single(props, "BDAY", birthday)
    if urls is not None:
        props = _edit_list(
            props, "URL", current.urls, urls, lambda was, wanted: was == wanted,
            lambda wanted, base, was: _render("URL", wanted, base=base),
            lambda entry: entry, lambda entry: None,
        )
    if notes is not None and notes != (current.notes or ""):
        # `notes` is every NOTE of the card (`parse_contact`), so a change
        # replaces them all with one, over the first.
        first = next((prop for prop in props if prop.name == "NOTE"), None)
        note = [_render("NOTE", _escape(notes), base=first)] if notes else []
        props = _splice(props, "NOTE", note)
    if categories is not None and categories != current.categories:
        # A card can carry several CATEGORIES lines; a change replaces them all.
        value = ",".join(_escape(category) for category in categories)
        props = _splice(props, "CATEGORIES", [_render("CATEGORIES", value)] if value else [])
    if photo_data_url is not None:
        props = _splice(
            props, "PHOTO", [_photo_prop(photo_data_url, version)] if photo_data_url else [],
        )

    return newline.join(line for prop in props for line in prop.lines)

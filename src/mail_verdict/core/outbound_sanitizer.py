"""
Outbound HTML sanitisation -- the boundary that makes browser-composed,
pasted and quoted content safe to send as mail, applied once for every
producer of outbox.body_html: the compose API before insert_outbox(), and
this module's sibling quote endpoint in api/mails.py.

core/sanitizer.py (the inbound display sanitiser) keeps a message's own
styling intact behind an isolated Shadow DOM, because the message stays on
our own page. Outbound content leaves for other people's mail clients with
no isolation at all, so the allowlist here is much smaller: no class or
style attribute survives from the input, and the handful of declarations
mail actually needs -- the quote bar, a monospace code block, unwrapped
list items -- are set by this pass itself rather than passed through. The
one exception is the two fixed class values the compose editor's own
quote wrapper writes (gmail_quote, gmail_attr) -- the shape Gmail keys its
quote-collapsing UI on -- allowed by exact value rather than by name.
Exact-value matching stops a quoted message's own content from combining
one of these values with an extra token onto the same attribute; it does
not stop a sender writing the value verbatim, which passes exactly like
the composer's own wrapper. That forgery does not resolve to anything
today only because quoted-message-node.ts always reads the first
blockquote and the first .gmail_attr in document order, and the
composer's own wrapper is always outermost -- so a forged nested one is
never reached. The parser making that assumption is what keeps this an
observation rather than a bug, not this allowlist.
"""

from __future__ import annotations

import base64
import hashlib
import re
from collections.abc import Callable, Collection, Mapping
from html import escape, unescape

import nh3

from mail_verdict.core.sanitizer import StartTag, split_markup

ALLOWED_TAGS = {
    "p", "br", "strong", "em", "u", "s", "a",
    "h1", "h2", "h3", "h4", "h5", "h6",
    "ul", "ol", "li",
    "blockquote", "pre", "code", "hr",
    "table", "thead", "tbody", "tfoot", "tr", "td", "th",
    "img", "div",
}

ALLOWED_ATTRIBUTES: dict[str, set[str]] = {
    "a": {"href"},
    "blockquote": {"type"},
    # width/height are plain attributes, not a style declaration -- every
    # mail client honours them, and the editor's own resize handles write
    # them directly rather than a CSS width nh3 would strip anyway.
    "img": {"src", "alt", "width", "height"},
    "td": {"colspan", "rowspan"},
    "th": {"colspan", "rowspan"},
}

# nh3 matches these against an attribute's whole value, not per token, so
# anything other than exactly this string is dropped -- the quote wrapper
# never combines them with anything else, which is what makes an
# exact-value allowlist the right tool rather than a token filter.
# data-quoted-message="true" is what the compose editor's own quotedMessage
# node (ui/src/components/mail/editor/quoted-message-node.ts) matches on
# to reconstruct itself when a saved draft is reopened -- without it here,
# every draft carrying a quote would lose that marker on its first save
# and never round-trip back into the node again.
#
# data-checked is a checklist item's ticked state. It survives nh3 only so
# that the pass below can read it back off normalised markup and write a
# ballot-box glyph in its place -- matching it in the input instead would
# mean matching however the producer happened to quote it. The attribute
# itself is gone from the output; no mail client would render it, and a
# checkbox element is not the answer either, since clients strip form
# controls.
ALLOWED_TAG_ATTRIBUTE_VALUES: dict[str, dict[str, set[str]]] = {
    "div": {
        "class": {"gmail_quote", "gmail_attr"},
        "data-quoted-message": {"true"},
    },
    "blockquote": {"class": {"gmail_quote"}},
    "li": {"data-checked": {"true", "false"}},
}

# Gmail's own quote-bar values -- the shape every client recognises and
# renders, rather than an indent that only some of them apply on their own.
_BLOCKQUOTE_STYLE = "margin:0 0 0 .8ex;border-left:1px #ccc solid;padding-left:1ex"
_PRE_STYLE = "font-family:monospace;background:#f4f4f5;padding:8px 12px;border-radius:4px"

# ProseMirror's own list serialisation wraps each item's direct text in a
# paragraph. Word and Gmail both apply their own per-<p> margin, which
# otherwise renders as a blank line per bullet. A checklist item wraps that
# paragraph in a div as well (and a nested list sits inside the same div),
# which would otherwise put the glyph below on a line of its own.
# _unwrap_list_items removes both, each together with its own end tag.
_END_TAG_RE = re.compile(r"(</[a-zA-Z][a-zA-Z0-9]*\s*>)")
_VOID_TAGS = frozenset({"br", "hr", "img"})
# What a checklist becomes on the wire: a ballot box, ticked or not. Every
# client renders a character; none of them renders a form control. The
# separator is a non-breaking space so the box never ends a line on its own.
_TICKED = "\u2611\u00a0"
_UNTICKED = "\u2610\u00a0"
# A base64 data: image's src value, its payload as the group.
_DATA_BASE64_RE = re.compile(r"data:[^;,]*;base64,(.*)", re.IGNORECASE | re.DOTALL)


def sanitize_outbound_html(html: str, *, allow_cid: bool = False) -> str:
    """
    Make browser-composed, pasted or quoted HTML safe to send as mail.

    Three things happen in order: an nh3 allowlist strips everything
    outside the small vocabulary above (no class, no style, no script, no
    positioning); list items lose the paragraph wrapper their own
    serialisation adds; and the two declarations mail clients need but
    accept no class or stylesheet for -- the quote bar, a monospace code
    block -- are set directly, never read from the input, since nh3 has
    already dropped whatever style attribute it carried.

    Args:
        allow_cid: The compose API's own call site sets this for a
            message it is about to insert itself, where a cid: reference
            is the compose editor's own inline image and the matching
            outbox_attachments row is inserted alongside it in the same
            request -- see api/outbox.py. Left off (the default, and what
            the quote endpoint in api/mails.py always uses) a cid: image
            is dropped entirely rather than surviving as a reference to an
            attachment on a different, already-sent message that this one
            never carries -- a quoted original's own inline image, which
            nothing here re-attaches.
    """
    url_schemes = {"http", "https", "mailto"}
    if allow_cid:
        url_schemes.add("cid")
    cleaned = nh3.clean(
        html,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRIBUTES,
        tag_attribute_values=ALLOWED_TAG_ATTRIBUTE_VALUES,
        # rel/target are a browser concern; mail has no tab to open one
        # in, so nh3's default of injecting them is switched off rather
        # than allowlisted away tag by tag.
        link_rel=None,
        url_schemes=url_schemes,
        # A relative URL has no scheme for url_schemes to judge at all, so
        # without this a message's own /api/... attachment URL -- which
        # means nothing outside this application -- would otherwise pass
        # straight through.
        url_relative="deny",
    )
    return _rewrite_start_tags(_unwrap_list_items(cleaned), _finish_tag)


def _is_bare(part: str | StartTag, name: str) -> bool:
    """Whether `part` is a start tag `name` without attributes."""
    return isinstance(part, StartTag) and part.name == name and not part.attributes


def _unwrap_list_items(html: str) -> str:
    """`html` (nh3 output, so well nested) with each list item's leading
    paragraph, and the div a checklist item puts around it, taken out --
    start tag and its own end tag alike, wherever that end tag sits, so a
    nested list inside the div keeps its structure."""
    parts = split_markup(html)
    unwrapped: set[int] = set()
    for i, part in enumerate(parts):
        if not (isinstance(part, StartTag) and part.name == "li"):
            continue
        at = i + 2  # parts[i + 1] is the text between the tags
        if i + 1 >= len(parts) or parts[i + 1] != "":
            continue
        if at < len(parts) and _is_bare(parts[at], "div"):
            if at + 2 < len(parts) and parts[at + 1] == "" and _is_bare(parts[at + 2], "p"):
                unwrapped.update((at, at + 2))
        elif at < len(parts) and _is_bare(parts[at], "p"):
            unwrapped.add(at)
    out: list[str] = []
    open_tags: list[tuple[str, bool]] = []
    for i, part in enumerate(parts):
        if isinstance(part, StartTag):
            if part.name not in _VOID_TAGS:
                open_tags.append((part.name, i in unwrapped))
            if i not in unwrapped:
                out.append(part.text)
            continue
        for piece in _END_TAG_RE.split(part):
            if _END_TAG_RE.fullmatch(piece):
                name = piece[2:-1].strip().lower()
                depth = next(
                    (d for d in range(len(open_tags) - 1, -1, -1) if open_tags[d][0] == name),
                    None,
                )
                if depth is not None:
                    dropped = open_tags[depth][1]
                    del open_tags[depth:]
                    if dropped:
                        continue
            out.append(piece)
    return "".join(out)


def _rewrite_start_tags(html: str, rewrite: Callable[[StartTag], str]) -> str:
    """`html` with every start tag replaced by what `rewrite` makes of it.
    Tags are parsed (split_markup), never searched for in the string, so text
    inside an attribute value -- however much it reads like another attribute
    or another tag -- is never taken for one."""
    return "".join(
        rewrite(part) if isinstance(part, StartTag) else part for part in split_markup(html)
    )


def _src(tag: StartTag) -> str | None:
    """The tag's src value as written (still HTML-escaped), if it has one."""
    return next((value for name, value, _ in tag.attributes if name == "src"), None)


def _with_src(tag: StartTag, src: str) -> str:
    """The tag written again with `src` (already HTML-escaped) as its src."""
    return tag.with_attributes(
        [(name, src, quote) if name == "src" else (name, value, quote)
         for name, value, quote in tag.attributes],
    )


def _finish_tag(tag: StartTag) -> str:
    """One start tag of nh3's output as it is sent: a source-less image
    dropped, the quote bar and the code block styled, a checklist item's
    ticked state written as a ballot box."""
    # nh3 strips a disallowed src (a cid: reference, or a local /api/... URL
    # with nothing on the other end for a recipient) rather than the whole
    # tag, leaving a bare <img> with nothing to show. There is nothing to
    # attach such an image to, so the tag itself goes too.
    if tag.name == "img" and _src(tag) is None:
        return ""
    if tag.name == "blockquote":
        return tag.with_attributes([*tag.attributes, ("style", _BLOCKQUOTE_STYLE, '"')])
    if tag.name == "pre":
        return tag.with_attributes([*tag.attributes, ("style", _PRE_STYLE, '"')])
    if tag.name == "li":
        checked = next((v for name, v, _ in tag.attributes if name == "data-checked"), None)
        if checked is not None:
            rest = [attribute for attribute in tag.attributes if attribute[0] != "data-checked"]
            return tag.with_attributes(rest) + (_TICKED if checked == "true" else _UNTICKED)
    return tag.text


def drop_unresolved_cid_images(html: str, content_ids: Collection[str]) -> str:
    """Remove every cid: image of `html` (sanitize_outbound_html output
    with allow_cid) whose content id is not in `content_ids`, so what is
    left only references attachments that exist."""

    def keep(tag: StartTag) -> str:
        src = _src(tag) if tag.name == "img" else None
        if src is None or src[:4].lower() != "cid:" or unescape(src[4:]) in content_ids:
            return tag.text
        return ""

    return _rewrite_start_tags(html, keep)


def data_images_to_cid(html: str, cid_by_sha256: Mapping[bytes, str]) -> str:
    """Point every base64 data: image of `html` whose decoded bytes hash
    (SHA-256) to a key of `cid_by_sha256` at that attachment's cid:
    reference. PostIMAP's parser inlines a message's cid: images as data:
    URIs, so a mirrored draft's own images are only recognisable by their
    bytes. Any other data: image is left as it is."""

    def swap(tag: StartTag) -> str:
        src = _src(tag) if tag.name == "img" else None
        data = _DATA_BASE64_RE.fullmatch(src) if src is not None else None
        if data is None:
            return tag.text
        try:
            digest = hashlib.sha256(base64.b64decode(unescape(data.group(1)))).digest()
        except ValueError:
            return tag.text
        content_id = cid_by_sha256.get(digest)
        if content_id is None:
            return tag.text
        return _with_src(tag, f"cid:{escape(content_id)}")

    return _rewrite_start_tags(html, swap)

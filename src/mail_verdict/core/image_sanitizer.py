"""
Read-time image blocking for email privacy.

Strips remote <img> tags from HTML unless the sender or domain is
in the account's image exception allowlist. Inline images (data: URIs,
cid: references) are always preserved.

Separate from the store-time nh3 XSS sanitizer in sanitizer.py.
"""

from __future__ import annotations

import html
import re

from mail_verdict.core.sanitizer import (
    Attribute,
    StartTag,
    refilter_style_declarations,
    refilter_stylesheet_css,
    split_markup,
)

# Every tag-level decision below is made on parsed start tags
# (sanitizer.split_markup), never on the string: text inside one attribute
# that reads like `data-x-src='...'` stays text, and is never turned into
# an attribute of its own.

_REMOTE_URL_RE = re.compile(r"^https?://", re.IGNORECASE)

# Markers of a blocked remote fetch: an inline style's or a <style> block's
# neutralised url(), and the legacy background= attribute. Counted as a
# blocked image so the banner tells the truth: a tracking pixel in CSS is
# blocked for the same reason and needs the same consent. The two style
# markers are distinct names because they carry the value in different
# shapes: an inline style's original is restored into an attribute, a
# <style> tag's into the tag's own text content.
_BLOCKED_MARKERS = frozenset({"data-x-style", "data-x-stylesheet", "data-x-bg"})


def _is_remote_image(tag: StartTag) -> bool:
    """An <img> that would fetch from the network, or one already blocked."""
    return tag.name == "img" and any(
        name == "data-x-src" or (name == "src" and value is not None and bool(
            _REMOTE_URL_RE.match(value)
        ))
        for name, value, _ in tag.attributes
    )


def strip_remote_images(html: str) -> tuple[str, bool]:
    """
    Remove all remote <img> tags from HTML.

    Preserves inline images with data: URIs and cid: references.
    Also detects data-x-src attributes (from store-time sanitizer)
    as indicators of blocked remote images.

    Args:
        html: Sanitized email HTML

    Returns:
        Tuple of (stripped HTML, whether any remote images were found)
    """
    has_remote = False
    out: list[str] = []
    for part in split_markup(html):
        if isinstance(part, str):
            out.append(part)
            continue
        if any(name in _BLOCKED_MARKERS for name, _, _ in part.attributes):
            has_remote = True
        if _is_remote_image(part):
            has_remote = True
            continue
        out.append(part.text)
    return "".join(out), has_remote


_SAFE_SCHEME_RE = re.compile(r"^https?://", re.IGNORECASE)
_URL_RE = re.compile(r"url\(\s*['\"]?\s*([^'\")]+?)\s*['\"]?\s*\)", re.IGNORECASE)


def _only_safe_urls(css: str) -> str:
    """Every url() that is not http(s) replaced by url(about:blank) --
    allowing a sender's images is not consent to a javascript: or data: url
    reappearing in a rule."""
    return _URL_RE.sub(
        lambda m: m.group(0) if _SAFE_SCHEME_RE.match(m.group(1)) else "url(about:blank)", css,
    )


def _restored_style(preserved: str) -> str:
    """A preserved style put back, as the attribute value to write.

    The stored value re-runs the same escaping/parse-error filter
    sanitizer.py applies at store time (refilter_style_declarations)
    rather than being trusted outright -- data-x-style is no longer
    something a sender can write directly, but a stored value proves
    nothing about how it got there, and this is what stops the two paths
    drifting apart again in the future. Only after that does it get the
    same scheme check the src path gets.
    """
    refiltered = refilter_style_declarations(html.unescape(preserved))
    return html.escape(_only_safe_urls(refiltered), quote=True)


def _restored_stylesheet(preserved: str, safe_content: str) -> str:
    """A <style> tag's preserved original CSS, as its content.

    A <style> tag's content is never entity-decoded by a browser, so the
    preserved value -- HTML-attribute-escaped at sanitize time, since that
    is what it was stored as -- is unescaped before anything else runs on
    it. It is then re-run through the same rule/declaration filter
    sanitizer.py applies at store time (refilter_stylesheet_css) rather
    than trusted outright: a stored value proves nothing about how it got
    there, and splicing an unfiltered string in as a <style> tag's raw
    content is exactly the route a sender's own `</style>` once used to
    break out of the tag entirely. Falling back to the tag's own safe
    content -- what rendered by default before any allowlisting -- if
    re-filtering rejects the value outright is safer than rendering
    nothing. Only once that filter has run does the scheme check apply.
    """
    refiltered = refilter_stylesheet_css(html.unescape(preserved))
    return _only_safe_urls(refiltered) if refiltered else safe_content


def _restore_tag(tag: StartTag) -> str:
    """One start tag with its data-x-* markers turned back into what they
    stood for: src and background only for an http(s) URL -- javascript:,
    vbscript: or data: are dropped -- and the preserved style in place of
    the neutralised one."""
    names = {name for name, _, _ in tag.attributes}
    if not names & {"data-x-src", "data-x-bg", "data-x-style"}:
        return tag.text
    attributes: list[Attribute] = []
    for name, value, quote in tag.attributes:
        if name in ("data-x-src", "data-x-bg"):
            if value is not None and _SAFE_SCHEME_RE.match(value):
                attributes.append(("src" if name == "data-x-src" else "background", value, '"'))
        elif name == "data-x-style":
            attributes.append(("style", _restored_style(value or ""), '"'))
        elif name == "style" and "data-x-style" in names:
            continue
        else:
            attributes.append((name, value, quote))
    return tag.with_attributes(attributes)


def restore_remote_images(html: str) -> str:
    """
    Restore data-x-src attributes back to src for rendering with images allowed.

    Only restores URLs with http:// or https:// schemes. Other schemes
    (javascript:, vbscript:, data:) are dropped to prevent XSS. The legacy
    background= attribute is restored the same way (sanitizer.py keeps it
    rewritten rather than stripped so an allowlisted sender can get it
    back), and so are a neutralised inline style and <style> block.

    Args:
        html: Sanitized email HTML with data-x-src attributes

    Returns:
        HTML with safe data-x-src converted back to src
    """
    out: list[str] = []
    preserved_stylesheet: str | None = None
    for part in split_markup(html):
        if isinstance(part, str):
            if preserved_stylesheet is not None:
                # The content right after a <style> tag that kept its original.
                out.append(_restored_stylesheet(preserved_stylesheet, part))
                preserved_stylesheet = None
            else:
                out.append(part)
        elif part.name == "style" and any(
            name == "data-x-stylesheet" for name, _, _ in part.attributes
        ):
            preserved_stylesheet = next(
                value or "" for name, value, _ in part.attributes if name == "data-x-stylesheet"
            )
            out.append(part.with_attributes(
                [a for a in part.attributes if a[0] != "data-x-stylesheet"]
            ))
        else:
            out.append(_restore_tag(part))
    return "".join(out)


def extract_sender_domain(email_addr: str | None) -> str | None:
    """
    Extract the domain from an email address.

    Args:
        email_addr: Email address string (may contain display name)

    Returns:
        Domain portion or None if not parseable
    """
    if not email_addr:
        return None
    # Handle "Name <email@domain.com>" format
    match = re.search(r"[\w.+-]+@([\w.-]+)", email_addr)
    if match:
        return match.group(1).lower()
    return None


def extract_sender_email(email_addr: str | None) -> str | None:
    """
    Extract the bare email address from a from_addr string.

    Args:
        email_addr: Email address string (may contain display name)

    Returns:
        Bare email address or None if not parseable
    """
    if not email_addr:
        return None
    match = re.search(r"([\w.+-]+@[\w.-]+)", email_addr)
    if match:
        return match.group(1).lower()
    return None

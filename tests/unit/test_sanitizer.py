"""Tests for HTML email sanitizer: tag stripping, image blocking, CID preservation."""

from __future__ import annotations

import re
from collections.abc import Callable
from html import unescape
from pathlib import Path

import pytest
import tinycss2
from selectolax.lexbor import LexborHTMLParser

from mail_verdict.core.image_sanitizer import restore_remote_images
from mail_verdict.core.sanitizer import ALLOWED_ATTRIBUTES, ALLOWED_TAGS, sanitize_email_html


class TestRemoteImageBlocking:
    """Tests for remote image URL rewriting."""

    def test_blocks_http_image(self) -> None:
        """HTTP image src is rewritten to data-x-src."""
        html = '<img src="http://tracker.example.com/pixel.gif">'
        result = sanitize_email_html(html)
        assert ' src="http' not in result
        assert "data-x-src=" in result
        assert "tracker.example.com" in result

    def test_blocks_https_image(self) -> None:
        """HTTPS image src is rewritten to data-x-src."""
        html = '<img src="https://cdn.example.com/logo.png" alt="logo">'
        result = sanitize_email_html(html)
        assert "data-x-src=" in result
        assert 'alt="logo"' in result

    def test_preserves_cid_image(self) -> None:
        """CID references are NOT rewritten (inline MIME images are safe)."""
        html = '<img src="cid:image001@example.com">'
        result = sanitize_email_html(html)
        assert "cid:image001@example.com" in result

    def test_blocks_background_attribute(self) -> None:
        """Background attribute URLs are rewritten to data-x-bg."""
        html = '<table><tr><td background="http://example.com/bg.jpg">cell</td></tr></table>'
        result = sanitize_email_html(html)
        assert "data-x-bg=" in result
        assert 'background=' not in result

    @pytest.mark.parametrize(
        "html",
        [
            '<table bgcolor="#FF6633"><tr><td>x</td></tr></table>',
            '<table><tr bgcolor="#FF6633"><td>x</td></tr></table>',
            '<table><tr><td bgcolor="#FF6633">x</td></tr></table>',
            '<table><tr><th bgcolor="#FF6633">x</th></tr></table>',
        ],
    )
    def test_keeps_bgcolor(self, html: str) -> None:
        """A table-built button keeps the colour its white label sits on."""
        assert 'bgcolor="#FF6633"' in sanitize_email_html(html)

    def test_single_quoted_src(self) -> None:
        """Single-quoted src is also rewritten."""
        html = "<img src='http://tracker.example.com/pixel.gif'>"
        result = sanitize_email_html(html)
        assert "data-x-src=" in result


class TestDangerousTagRemoval:
    """Tests for stripping dangerous HTML elements."""

    def test_strips_script_tags(self) -> None:
        """Script tags are removed."""
        html = '<p>Hello</p><script>alert("xss")</script>'
        result = sanitize_email_html(html)
        assert "<script" not in result
        assert "alert" not in result

    def test_strips_iframe(self) -> None:
        """Iframe tags are removed."""
        html = '<iframe src="http://evil.com"></iframe><p>Safe</p>'
        result = sanitize_email_html(html)
        assert "<iframe" not in result
        assert "Safe" in result

    def test_strips_embed(self) -> None:
        """Embed tags are removed."""
        html = '<embed src="flash.swf"><p>text</p>'
        result = sanitize_email_html(html)
        assert "<embed" not in result

    def test_strips_object(self) -> None:
        """Object tags are removed."""
        html = '<object data="malware.exe"></object><p>ok</p>'
        result = sanitize_email_html(html)
        assert "<object" not in result

    def test_strips_form(self) -> None:
        """Form tags are removed (phishing prevention)."""
        html = '<form action="http://evil.com"><input type="text"></form>'
        result = sanitize_email_html(html)
        assert "<form" not in result


class TestSafeTagPreservation:
    """Tests for preserving safe formatting tags."""

    def test_preserves_basic_formatting(self) -> None:
        """Basic formatting tags pass through."""
        html = "<p><strong>Bold</strong> and <em>italic</em></p>"
        result = sanitize_email_html(html)
        assert "<strong>" in result
        assert "<em>" in result
        assert "<p>" in result

    def test_preserves_links(self) -> None:
        """Anchor tags are preserved with safe attributes."""
        html = '<a href="https://example.com" title="link">Click</a>'
        result = sanitize_email_html(html)
        assert "<a " in result
        assert 'href="https://example.com"' in result

    def test_preserves_a_reply_blockquotes_cite_type(self) -> None:
        """Purely informational, and the one cross-client signal the
        reading pane's quote-collapsing relies on."""
        html = '<blockquote type="cite">quoted</blockquote>'
        result = sanitize_email_html(html)
        assert 'type="cite"' in result

    def test_preserves_tables(self) -> None:
        """Table tags pass through."""
        html = "<table><tr><td>Cell</td></tr></table>"
        result = sanitize_email_html(html)
        assert "<table>" in result
        assert "<td>" in result

    def test_preserves_lists(self) -> None:
        """List tags pass through."""
        html = "<ul><li>Item 1</li><li>Item 2</li></ul>"
        result = sanitize_email_html(html)
        assert "<ul>" in result
        assert "<li>" in result

    def test_an_id_and_its_fragment_link_survive(self) -> None:
        """A long newsletter's own table of contents -- an in-page link
        to one of its own headings -- can only work if both the id and
        the #fragment href it targets survive. Neither can collide with
        anything of this application's own inside an isolated shadow
        root, so both are allowed."""
        html = '<a href="#toc-1">Jump</a><h2 id="toc-1">Section</h2>'
        result = sanitize_email_html(html)
        assert 'href="#toc-1"' in result
        assert 'id="toc-1"' in result

    @pytest.mark.parametrize(
        "tag",
        [
            "figure", "figcaption", "details", "summary", "small", "mark",
            "section", "article", "header", "footer", "nav", "cite", "kbd",
        ],
    )
    def test_structural_tags_matching_the_clients_own_allowlist_survive(
        self, tag: str,
    ) -> None:
        """Already in the client's own DOMPurify allowlist
        (email-renderer.tsx) -- unwrapped here only because this list had
        never been brought up to match it, which made the client entries
        dead rather than doing anything."""
        result = sanitize_email_html(f"<{tag}>x</{tag}>")
        assert f"<{tag}>" in result

    def test_wbr_survives(self) -> None:
        """A void element -- no content of its own to round-trip, unlike
        the tags above."""
        assert "<wbr" in sanitize_email_html("one<wbr>two")

    def test_table_structure_tags_survive_in_their_own_valid_context(self) -> None:
        """caption/col/colgroup are only valid HTML inside a <table> --
        the ordinary HTML5 tree construction rules drop them anywhere
        else, which is not this sanitizer's own doing."""
        result = sanitize_email_html(
            "<table><caption>Totals</caption><colgroup><col></colgroup>"
            "<tbody><tr><td>1</td></tr></tbody></table>"
        )
        assert "<caption>Totals</caption>" in result
        assert "<colgroup>" in result
        assert "<col" in result


class TestEdgeCases:
    """Tests for edge cases."""

    def test_empty_string(self) -> None:
        """Empty string returns empty."""
        assert sanitize_email_html("") == ""

    def test_plain_text(self) -> None:
        """Plain text passes through."""
        result = sanitize_email_html("Hello, world!")
        assert "Hello, world!" in result

    def test_mixed_safe_and_dangerous(self) -> None:
        """Mixed content preserves safe, strips dangerous."""
        html = (
            '<p>Hello</p>'
            '<script>evil()</script>'
            '<img src="http://tracker.com/px.gif">'
            '<a href="https://safe.com">link</a>'
        )
        result = sanitize_email_html(html)
        assert "<p>" in result
        assert "<script" not in result
        assert "data-x-src=" in result
        assert "<a " in result


class TestCssRemoteContent:
    """A style attribute can fetch a remote resource, and used to.

    Blocking only img src and the background attribute left CSS as an open
    door: background-image, background, list-style-image, border-image,
    content and cursor all take a url(), and every one of them made a request
    when the message was opened. A tracking pixel does not have to be an
    <img>, and a sender who wants to track knows that.
    """

    @pytest.mark.parametrize(
        "css",
        [
            "background-image:url(https://t.test/p.gif)",
            "background:url(https://t.test/p.gif)",
            "list-style-image:url(https://t.test/p.gif)",
            "border-image:url(https://t.test/p.gif)",
            "content:url(https://t.test/p.gif)",
            "cursor:url(https://t.test/p.gif),auto",
        ],
    )
    def test_no_css_property_can_reach_the_network(self, css: str) -> None:
        """Whichever property carries the url(), the fetch is dead."""
        out = sanitize_email_html(f'<div style="{css}">x</div>')
        assert "t.test" not in out.split("data-x-")[0]

    def test_a_quoted_or_single_quoted_url_is_caught_too(self) -> None:
        """Quoting style must not be a way around it."""
        for html in (
            "<div style='background:url(https://t.test/p.gif)'>x</div>",
            '<div style=\'background:url("https://t.test/p.gif")\'>x</div>',
        ):
            assert "t.test" not in sanitize_email_html(html).split("data-x-")[0]

    def test_the_rest_of_the_style_survives(self) -> None:
        """Only the url() is neutralised, so the message still looks right."""
        out = sanitize_email_html(
            '<div style="color:red;background:url(https://t.test/p.gif);margin:4px">x</div>'
        )
        assert "color:red" in out
        assert "margin:4px" in out

    def test_an_inline_attachment_reference_is_left_alone(self) -> None:
        """cid: is the message's own attachment, not a remote fetch."""
        out = sanitize_email_html('<div style="background:url(cid:logo)">x</div>')
        assert "url(cid:logo)" in out
        assert "data-x-style" not in out

    def test_a_style_with_nothing_remote_is_untouched(self) -> None:
        """No url() means nothing to block and nothing to preserve."""
        out = sanitize_email_html('<div style="color:blue">x</div>')
        assert "color:blue" in out
        assert "data-x-style" not in out


def _element_attributes(markup: str) -> list[tuple[str, str]]:
    """Every element's attribute names, read by an HTML5 parser the way a
    browser reads the markup."""
    return [
        (node.tag, name)
        for node in LexborHTMLParser(markup).css("*")
        if node.tag not in ("html", "head", "body")
        for name in node.attributes
    ]


def _unexpected_attributes(markup: str) -> list[tuple[str, str]]:
    """Attributes the allowlist never lets through, beyond what the image
    blocking itself writes."""
    ours = {"rel", "data-x-src", "data-x-bg", "data-x-style", "data-x-stylesheet"}
    return [
        (tag, name) for tag, name in _element_attributes(markup)
        if name not in ALLOWED_ATTRIBUTES.get(tag, set()) | ALLOWED_ATTRIBUTES["*"] | ours
    ]


class TestAttributeTextStaysInItsAttribute:
    """Text inside one attribute's value that reads like another attribute,
    or like a tag, stays text: after sanitising, after blocking images and
    after restoring them, every element carries only allowed attributes."""

    @pytest.mark.parametrize("source", [
        '<img alt="style=" title=" src=https://tracker.example/p.gif x=">'
        '<a href="https://ok.example/">z</a>',
        "<img alt=\"src='https://a.example/ x' onerror=1 \" src=\"cid:x\">",
        "<img src=\"https://ok.example/a.png\" "
        "alt=\"data-x-src='https://a.example/ style=position:fixed;top:0 x='\">",
        "<img src=\"cid:a\" alt=\"data-x-bg='https://a.example/ onerror=1 x='\">",
        "<a title=\"data-x-style='color:red' onclick=1 x\" "
        "style=\"background:url(https://tracker.example/b.gif)\">y</a>",
    ])
    def test_every_element_keeps_only_allowed_attributes(self, source: str) -> None:
        from mail_verdict.core.image_sanitizer import strip_remote_images

        sanitized = sanitize_email_html(source)
        assert _element_attributes(sanitized), sanitized
        assert _unexpected_attributes(sanitized) == []
        assert _unexpected_attributes(strip_remote_images(sanitized)[0]) == []
        assert _unexpected_attributes(restore_remote_images(sanitized)) == []

    def test_text_reading_like_a_source_loads_nothing(self) -> None:
        from mail_verdict.core.image_sanitizer import strip_remote_images

        sanitized = sanitize_email_html(
            '<img alt="style=" title=" src=https://tracker.example/p.gif x=">'
        )
        stripped, _ = strip_remote_images(sanitized)
        images = LexborHTMLParser(stripped).css("img")
        assert images, stripped
        assert [i.attributes.get("src") for i in images] == [None]


class TestAttributeQuotingCannotBypassBlocking:
    """A sender writes the HTML, so they choose the quoting.

    Matching attributes in the raw message means matching every shape a
    sender might produce, and an unquoted attribute slips a pattern written
    for quoted ones -- silently, because the rewrite simply does not fire
    and nothing downstream can tell. Sanitizing first normalises every
    attribute to one form, so there is one shape to match.
    """

    @pytest.mark.parametrize(
        "html",
        [
            '<div style=background-image:url(http://evil.test/t.png)>x</div>',
            '<div style="background-image:url(http://evil.test/t.png)">x</div>',
            "<div style='background:url(http://evil.test/t.png)'>x</div>",
            "<img src=http://evil.test/p.gif>",
            '<img src="http://evil.test/p.gif">',
        ],
    )
    def test_however_it_is_quoted_it_is_blocked(self, html: str) -> None:
        """The remote reference never survives into a live attribute."""
        out = sanitize_email_html(html)
        assert "evil.test" not in out.split("data-x-")[0]


class TestContentCannotEscapeItsBox:
    """A shadow root isolates styles but does not contain layout.

    position:fixed resolves against the viewport, not the element it was
    rendered into -- so a message could cover the entire application. Wrap
    that in a link and the renderer's own click handling turns a click
    anywhere into a navigation the sender chose.
    """

    @pytest.mark.parametrize(
        "declaration",
        [
            "position:fixed", "position:absolute",
            "z-index:99999",
            "top:0", "left:0", "inset:0",
        ],
    )
    def test_escaping_declarations_are_dropped(self, declaration: str) -> None:
        """Each is removed rather than inspected for a safe value."""
        prop = declaration.split(":")[0]
        out = sanitize_email_html(f'<div style="{declaration};color:red">x</div>')
        assert prop not in out
        assert "color:red" in out, "ordinary layout must survive"

    def test_position_sticky_is_allowed_by_value(self) -> None:
        """Clipped by the same overflow/containment as ordinary flow
        content -- it cannot escape the way fixed/absolute can, so it is
        the one position value the blanket property drop does not take."""
        out = sanitize_email_html('<div style="position:sticky;top:0;color:red">x</div>')
        assert "position:sticky" in out
        assert "top" not in out
        assert "color:red" in out

    @pytest.mark.parametrize(
        "declaration",
        [
            "transform:translate(0,-100px)", "translate:0 -100px",
            "rotate:45deg", "scale:2", "perspective:100px",
        ],
    )
    def test_transforms_are_allowed_now_that_host_cannot_be_argued_with(
        self, declaration: str,
    ) -> None:
        """A transform cannot resolve outside `contain: layout paint`'s own
        containing block once :host is not sender-writable -- real
        rendering fidelity for no new capability."""
        prop = declaration.split(":")[0]
        out = sanitize_email_html(f'<div style="{declaration};color:red">x</div>')
        assert f"{prop}:" in out
        assert "color:red" in out

    def test_a_full_page_overlay_is_defused(self) -> None:
        """The whole shape, not just one property of it."""
        out = sanitize_email_html(
            '<a href="http://evil.test/"><div style="position:fixed;top:0;left:0;'
            'width:100vw;height:100vh;z-index:9">Click</div></a>'
        )
        assert "position" not in out
        assert "z-index" not in out

    def test_allowing_images_does_not_revive_them(self) -> None:
        """The preserved original is the stripped one, so restoring is safe."""
        from mail_verdict.core.image_sanitizer import restore_remote_images

        out = sanitize_email_html(
            '<div style="position:fixed;background:url(http://evil.test/p.gif)">x</div>'
        )
        assert "position" not in restore_remote_images(out)


class TestCssParsingCannotBeSyntaxedAround:
    """Matching a property name with `declaration.split(":", 1)[0]` is not
    how CSS is parsed, so it is not how CSS has to be written either.

    A comment between the name and the colon, or a hex escape inside the
    name, both parse as an ordinary declaration in every browser and both
    slipped past a string-split check untouched -- proven against a real
    shadow root in Chrome: the message covered the full viewport at
    z-index 2147483647 and took every click in the application.
    """

    def test_a_css_comment_cannot_hide_the_property_name(self) -> None:
        """top/**/:0 is `top:0` to a browser, and must be to the sanitizer too."""
        out = sanitize_email_html('<div style="top/**/:0;color:red">x</div>')
        assert "top" not in out
        assert "color:red" in out

    def test_a_hex_escape_cannot_hide_the_property_name(self) -> None:
        r"""p\6fsition is `position` to a browser -- \6f is the escape for 'o'."""
        out = sanitize_email_html('<div style="p\\6fsition:fixed;color:red">x</div>')
        assert "fixed" not in out
        assert "color:red" in out

    def test_the_full_proven_overlay_payload_is_defused(self) -> None:
        """The exact combination that took every click over a real shadow root."""
        out = sanitize_email_html(
            '<a href="https://attacker.example/phish" rel="noopener noreferrer">'
            '<div style="p\\6fsition:fixed; top/**/:0; left/**/:0; width:100vw; '
            'height:100vh; z-index/**/:2147483647; background:#ffffff">'
            "<h1>Click</h1></div></a>"
        )
        assert "fixed" not in out
        assert "z-index" not in out
        assert "2147483647" not in out

    def test_a_vendor_prefixed_name_is_caught_under_its_bare_form(self) -> None:
        """_canonical_property_name folds any vendor prefix onto the name
        it varies, whichever property carries one -- transform itself no
        longer escapes (see TestContentCannotEscapeItsBox), so this proves
        the folding mechanism against position instead, the synthetic
        -moz- prefix standing in for whichever real one a browser ships."""
        out = sanitize_email_html(
            '<div style="-moz-position:fixed;color:red">x</div>'
        )
        assert "position" not in out
        assert "color:red" in out

    @pytest.mark.parametrize("wrap", [
        lambda css: f'<div style="{css}">x</div>',
        lambda css: f"<style>.a {{ {css} }}</style><div class='a'>x</div>",
        lambda css: f"<style>@font-face {{ {css} }}</style>",
    ])
    def test_a_property_name_that_is_not_a_plain_identifier_is_dropped(
        self, wrap: Callable[[str], str],
    ) -> None:
        r"""A name is an identifier, and an escape lets an identifier hold
        `;`, `:` or `(`; written back unescaped, those would be read as
        declarations of their own. color\3a red is one declaration whose
        name merely contains a colon."""
        out = sanitize_email_html(wrap("x\\;margin\\:0\\;y:1; colo\\72\\3a red:1; padding:2px"))
        declarations = [
            node.lower_name
            for block in re.findall(r'style="([^"]*)"|\{([^{}]*)\}', out)
            for text in block if text
            for node in tinycss2.parse_declaration_list(unescape(text))
            if node.type == "declaration"
        ]
        assert declarations == ["padding"], out

    def test_an_escaped_url_function_name_cannot_hide_a_tracking_pixel(self) -> None:
        r"""ur\6c( is `url(` to a browser -- the same escape, not the same target."""
        out = sanitize_email_html('<div style="background:ur\\6c(https://evil.test/p.gif)">x</div>')
        assert "evil.test" not in out.split("data-x-")[0]


class TestAValueCannotAskForTheDevicesScheme:
    """`if()` can test media features, the colour scheme among them, from
    inside one value -- out of reach of everything that reads rules."""

    @pytest.mark.parametrize("source", [
        '<p style="display:if(media(prefers-color-scheme:dark): none; else: block);'
        'margin:0">x</p>',
        '<p style="width:calc(if(media(prefers-color-scheme:dark): 0px; else: 9px) * 2);'
        'margin:0">x</p>',
        "<style>p{display:IF(media(prefers-color-scheme:dark): none);margin:0}</style><p>x</p>",
    ])
    def test_a_value_calling_if_is_dropped(self, source: str) -> None:
        out = sanitize_email_html(source)
        assert "margin:0" in out
        assert "prefers-color-scheme" not in out.lower()


class TestDeeplyNestedCssCannotFailTheMessage:
    """Parsing and filtering CSS recurse once per bracket level, so a value
    nested hundreds deep would exhaust the stack and turn the whole message
    into an error that keeps it, and its conversation, from opening."""

    @pytest.mark.parametrize("source", [
        '<p style="background:' + "a(" * 900 + ")" * 900 + '">x</p>',
        '<p style="margin:' + "(" * 3000 + ")" * 3000 + '">x</p>',
        "<style>p{background:" + "a(" * 1100 + ")" * 1100 + "}</style><p>x</p>",
        "<style>" + "@media screen{" * 1500 + "p{color:red}" + "}" * 1500 + "</style><p>x</p>",
        "<style>" + ":is(" * 1500 + "p" + ")" * 1500 + "{color:red}</style><p>x</p>",
    ])
    def test_the_message_still_renders(self, source: str) -> None:
        out = sanitize_email_html(source)
        assert ">x</p>" in out
        assert "a(a(" not in restore_remote_images(out)

    def test_ordinary_nesting_is_kept(self) -> None:
        out = sanitize_email_html(
            "<style>@media screen{@supports (display:grid){p{width:calc(100% - (2 * 8px))}}}"
            "</style><p>x</p>"
        )
        assert "calc(100% - (2 * 8px))" in out


class TestMalformedCssCannotBreakOutOfTheAttribute:
    """A style value is spliced back into markup, so whatever the tokenizer
    hands back has to be escaped there.

    A CSS tokenizer recovering from malformed input echoes the malformed
    text back rather than discarding it, and an unterminated string comes
    back carrying the quote that opened it and nothing that closes it.
    Spliced unescaped, that quote ends the attribute early and every
    character after it becomes markup -- on an element that has already
    passed the tag and attribute allowlist, so an event handler arrives on
    a tag nothing approved it for. The backend's contract is that its
    output is safe to embed anywhere, and `GET /api/mails/{id}` hands
    `body_html` to any API consumer, so this cannot rest on the browser
    client happening to sanitize a second time.

    Only the single-quoted CSS string reaches this: nh3 escapes a double
    quote to an entity before the rewrite sees it, so the other shapes here
    cover the neighbourhood rather than reproduce the defect.
    """

    @staticmethod
    def _attributes(html: str) -> dict[str, str | None]:
        """Every attribute a real HTML parser sees on the first tag."""
        from html.parser import HTMLParser

        found: dict[str, str | None] = {}

        class Collector(HTMLParser):
            def handle_starttag(
                self, tag: str, attrs: list[tuple[str, str | None]],
            ) -> None:
                found.update(dict(attrs))

        Collector().feed(html)
        return found

    @pytest.mark.parametrize(
        "html",
        [
            pytest.param(
                '<img src="cid:x" style="background:url(\'cid: '
                'onerror=alert(1) foo=bar" alt="x">',
                id="unterminated-single-quote",
            ),
            pytest.param(
                '<img src="cid:x" style=\'background:url("cid: '
                "onerror=alert(1) foo=bar' alt=\"x\">",
                id="unterminated-double-quote",
            ),
            pytest.param(
                '<div style="background:url(\'http://evil.test/t.gif '
                'onerror=alert(1) x=y">hi</div>',
                id="unterminated-on-the-remote-url-branch",
            ),
        ],
    )
    def test_an_unterminated_string_cannot_inject_an_attribute(self, html: str) -> None:
        attributes = self._attributes(sanitize_email_html(html))
        injected = [name for name in attributes if name.startswith("on")]
        assert not injected, f"event handler injected: {injected} in {attributes}"

    def test_a_legitimate_remote_url_still_round_trips(self) -> None:
        """The escaping must not cost the image-consent layer its original."""
        cleaned = sanitize_email_html(
            '<div style="color:red;background:url(&quot;http://evil.test/p.gif&quot;)">'
            "ok</div>"
        )
        attributes = self._attributes(cleaned)
        assert "data-x-style" in attributes
        assert "about:blank" in (attributes.get("style") or "")


class TestQuotedCssStringsSurviveSanitization:
    """nh3 runs first and entity-encodes a `"` inside an attribute value as
    &quot; -- captured verbatim, that text still carries the `;` from
    inside the quote, so a quoted font stack tokenises into garbage and
    parse errors unless it is unescaped before tinycss2 ever parses it.
    Quoted font-family is the single most common style pattern in real
    newsletters, so this is not a corner case.
    """

    def test_a_quoted_font_family_round_trips(self) -> None:
        out = sanitize_email_html(
            '<div style=\'font-family:"Open Sans", Arial; color:red\'>x</div>'
        )
        attributes = TestMalformedCssCannotBreakOutOfTheAttribute._attributes(out)
        style = attributes.get("style") or ""
        assert "Open Sans" in style
        assert "color:red" in style
        # Never double-escaped -- exactly one round of entity-encoding.
        assert "&amp;quot;" not in out

    def test_a_quoted_content_value_round_trips(self) -> None:
        out = sanitize_email_html('<div style=\'content:"→"\'>x</div>')
        attributes = TestMalformedCssCannotBreakOutOfTheAttribute._attributes(out)
        assert "→" in (attributes.get("style") or "")

    def test_a_quoted_remote_url_inside_a_double_quoted_attribute_is_still_blocked(
        self,
    ) -> None:
        """The unescape must not reopen the remote-url hole the escaping
        exists to close -- only the round-trip of harmless text changes."""
        out = sanitize_email_html(
            '<div style="background:url(&quot;https://evil.test/p.gif&quot;)">x</div>'
        )
        assert "evil.test" not in out.split("data-x-")[0]


class TestUrlStringFunctionsCannotEvadeDetection:
    """A remote reference does not have to be a url() token -- src() (a
    proposed general url() alternative) and image() (CSS Images level 4)
    both take a plain string argument, so a check keyed on url tokens
    alone misses them."""

    @pytest.mark.parametrize("fn", ["src", "image"])
    def test_a_remote_reference_via_the_function_is_neutralised(self, fn: str) -> None:
        out = sanitize_email_html(
            f'<div style="background:{fn}(&quot;https://evil.test/p.gif&quot;)">x</div>'
        )
        assert "evil.test" not in out.split("data-x-")[0]

    @pytest.mark.parametrize("fn", ["src", "image"])
    def test_a_local_reference_via_the_function_is_left_alone(self, fn: str) -> None:
        out = sanitize_email_html(f'<div style="background:{fn}(&quot;cid:logo&quot;)">x</div>')
        assert "cid:logo" in out
        assert "data-x-style" not in out

    @pytest.mark.parametrize("fn", ["image-set", "-webkit-image-set"])
    def test_an_image_set_string_is_neutralised(self, fn: str) -> None:
        """image-set() takes a bare string as well as a url() -- every
        current browser fetches it, so it is a tracking pixel exactly like
        a url() is."""
        out = sanitize_email_html(
            f'<div style="background-image:{fn}(&quot;https://evil.test/p.gif&quot; 1x)">x</div>'
        )
        assert "evil.test" not in out.split("data-x-")[0]
        assert "evil.test" in restore_remote_images(out)

    def test_an_image_set_string_in_a_stylesheet_is_neutralised(self) -> None:
        out = sanitize_email_html(
            '<style>.a{background-image:image-set("https://evil.test/p.gif" 1x)}</style>'
            '<div class="a">x</div>'
        )
        assert "evil.test" not in _rendered_stylesheet(out)
        assert "evil.test" in _rendered_stylesheet(restore_remote_images(out))

    @pytest.mark.parametrize("ref", ["var(--u)", "attr(title)"])
    def test_a_substituted_value_cannot_carry_a_url_in(self, ref: str) -> None:
        """A custom property holding a plain string is not a url() anywhere
        a check could see one, until the browser substitutes it into
        image-set() -- so a substitution there counts as a remote reference
        whatever it would resolve to."""
        out = sanitize_email_html(
            '<style>.a{--u:"https://evil.test/p.gif";'
            f"background-image:image-set({ref} 1x)}}</style>"
            '<div class="a" title="https://evil.test/t.gif">x</div>'
        )
        assert ref not in _rendered_stylesheet(out)
        assert ref in _rendered_stylesheet(restore_remote_images(out))

    def test_a_substituted_value_in_an_inline_style_is_neutralised_too(self) -> None:
        out = sanitize_email_html(
            "<div style=\"--u:'https://evil.test/p.gif';"
            'background-image:image-set(var(--u) 1x)">x</div>'
        )
        assert "var(--u) 1x" not in out.split("data-x-")[0]
        assert "var(--u) 1x" in restore_remote_images(out)


def _rendered_stylesheet(html: str) -> str:
    """The text a browser would actually apply from a message's <style>
    block -- its content, never the preserved original parked in its
    data-x-stylesheet attribute."""
    match = re.search(r"<style[^>]*>(.*?)</style>", html, re.DOTALL)
    assert match is not None, html
    return match.group(1)


class TestStructuralTagsDoNotLeakTheirTextAsCopy:
    """A tag outside the allowlist has its tag stripped, but by default
    only script and style also lose their text -- every other disallowed
    tag is unwrapped, hoisting its text into the surrounding body. An
    ESP-generated message routinely carries a `<head>` full of exactly
    this kind of markup ahead of the real content, so the leaked text
    lands at the very top of what renders."""

    def test_a_title_does_not_become_visible_copy(self) -> None:
        html = "<head><title>Weekly newsletter</title></head><body><p>Hello</p></body>"
        out = sanitize_email_html(html)
        assert "Weekly newsletter" not in out
        assert "<p>Hello</p>" in out

    def test_a_head_full_of_metadata_does_not_become_visible_copy(self) -> None:
        """A <style> tag survives as sanitised CSS -- see
        TestStylesheetPreservation -- but the metadata around it does not."""
        html = (
            "<html><head>"
            '<meta name="viewport" content="width=device-width">'
            "<title>Newsletter</title>"
            "<style>body{margin:0}</style>"
            "</head><body><p>Real content</p></body></html>"
        )
        out = sanitize_email_html(html)
        assert "Newsletter" not in out
        assert "width=device-width" not in out
        assert "<p>Real content</p>" in out

    def test_an_outlook_xml_block_does_not_leak(self) -> None:
        html = "<xml><o:p>Office namespace junk</o:p></xml><p>after</p>"
        out = sanitize_email_html(html)
        assert "Office namespace junk" not in out
        assert "<p>after</p>" in out

    def test_a_style_hidden_behind_the_legacy_comment_trick_still_applies(
        self,
    ) -> None:
        """<style><!-- ... --></style> is how old newsletters hide CSS from
        browsers that do not understand <style> -- real browsers, and
        tinycss2, both ignore the comment markers and apply the rule
        inside, so it belongs in the sanitised stylesheet rather than being
        read as a decoy to strip."""
        html = "<style><!--\nbody { color: red; }\n--></style><p>ok</p>"
        out = sanitize_email_html(html)
        assert "color:red" in out
        assert "<p>ok</p>" in out

    def test_an_ordinary_unknown_tag_still_keeps_its_text(self) -> None:
        """The fix must not become a general content-eater: a stray or
        custom inline tag with no security meaning still shows its text,
        exactly as before."""
        html = "<blink>Flashy but harmless</blink>"
        out = sanitize_email_html(html)
        assert "Flashy but harmless" in out

    def test_iframe_fallback_text_does_not_leak_either(self) -> None:
        html = '<iframe src="https://tracker.example/x">no iframe support</iframe><p>ok</p>'
        out = sanitize_email_html(html)
        assert "no iframe support" not in out
        assert "tracker.example" not in out
        assert "<p>ok</p>" in out


class TestDataImagesRenderAsDocumented:
    """A data: image is embedded, not a network fetch -- _LOCAL_URL_PREFIXES
    already says so, but nh3's url_schemes dropped the src attribute
    outright before that preservation logic ever got to see it, so the
    documented "preserved" behaviour never actually rendered anything."""

    def test_a_data_uri_image_survives_untouched(self) -> None:
        out = sanitize_email_html('<img src="data:image/png;base64,AAAA" alt="x">')
        assert 'src="data:image/png;base64,AAAA"' in out
        assert "data-x-src" not in out

    def test_a_data_uri_background_survives_untouched(self) -> None:
        out = sanitize_email_html(
            '<table><tr><td background="data:image/png;base64,AAAA">x</td></tr></table>'
        )
        assert 'background="data:image/png;base64,AAAA"' in out
        assert "data-x-bg" not in out

    def test_a_remote_image_is_still_blocked(self) -> None:
        """Allowing the data: scheme through must not reopen the remote
        case the rewrite exists for."""
        out = sanitize_email_html('<img src="https://tracker.example.com/pixel.gif">')
        assert "data-x-src=" in out
        assert ' src="https' not in out


class TestASenderCannotWriteTheInternalPreservationAttributesDirectly:
    """data-x-src, data-x-bg, data-x-style and data-x-stylesheet are this
    application's own protocol for a neutralised remote reference, added
    by rewrite_remote_images strictly *after* nh3.clean runs -- never
    something nh3 should see, let alone keep, in a sender's own input.
    Keeping them off nh3's allowlist is what stops a sender writing one
    directly and having its value restored later as if this module had
    produced it itself (see image_sanitizer.py's restore path)."""

    def test_a_sender_authored_data_x_style_is_stripped(self) -> None:
        out = sanitize_email_html(
            '<p data-x-style="position:fixed;top:0;left:0">hi</p>'
        )
        assert "data-x-style" not in out
        assert "<p>hi</p>" in out

    def test_a_sender_authored_data_x_stylesheet_is_stripped(self) -> None:
        """The attribute the reported overlay actually used: written
        directly on a <style> tag, its value never filtered by anything
        -- nh3 must never keep a copy that did not come from
        _rewrite_style_tag."""
        out = sanitize_email_html(
            '<style data-x-stylesheet="p{}</style><script>bad()</script>">'
            "p{color:blue}</style>"
        )
        assert "data-x-stylesheet" not in out
        assert "<script" not in out
        assert "color:blue" in out

    def test_a_sender_authored_data_x_src_is_stripped(self) -> None:
        out = sanitize_email_html('<img data-x-src="https://tracker.example/p.gif">')
        assert "data-x-src" not in out

    def test_a_sender_authored_data_x_bg_is_stripped(self) -> None:
        out = sanitize_email_html(
            '<table><tr><td data-x-bg="https://tracker.example/p.gif">x</td></tr></table>'
        )
        assert "data-x-bg" not in out

    def test_the_real_attribute_the_module_produces_still_survives(self) -> None:
        """The fix removes a sender's own copy, not the module's -- a
        real remote image still comes back rewritten exactly as before."""
        out = sanitize_email_html('<img src="https://tracker.example/p.gif">')
        assert 'data-x-src="https://tracker.example/p.gif"' in out


class TestStylesheetPreservation:
    """A message's own <style> block is sanitised rather than deleted.

    Every major mail client renders a sender's stylesheet; what they all do
    is sanitise it. The same declaration-level filter an inline style
    attribute already gets is reused for a stylesheet's own rules, media
    queries (including dark-mode ones) survive, @import does not, and every
    network-fetching value is gated behind the same sender allowlist that
    already governs remote images.
    """

    def test_an_ordinary_rule_survives(self) -> None:
        out = sanitize_email_html("<style>p { color: red; }</style><p>hi</p>")
        assert "<style>" in out
        assert "color:red" in out
        assert "<p>hi</p>" in out

    def test_a_dark_mode_media_query_survives(self) -> None:
        out = sanitize_email_html(
            "<style>@media (prefers-color-scheme: dark) "
            "{ body { color: #eee; background: #111; } }</style>"
        )
        assert "prefers-color-scheme: dark" in out
        assert "color:#eee" in out
        assert "background:#111" in out

    def test_a_supports_query_survives(self) -> None:
        out = sanitize_email_html(
            "<style>@supports (display: grid) { .g { display: grid; } }</style>"
        )
        assert "@supports" in out
        assert "display:grid" in out

    def test_keyframes_survive_with_their_declarations_filtered(self) -> None:
        """The keyframe selectors (0%, 100%) are not ordinary CSS selectors,
        but the declarations inside them get exactly the same treatment --
        position:fixed escapes the box, so it is dropped, from a keyframe
        rule exactly like from an ordinary one. transform is allowed now
        (see TestContentCannotEscapeItsBox), which is why this uses
        position rather than transform to prove the same-filter claim."""
        out = sanitize_email_html(
            "<style>@keyframes spin { 0% { opacity: 0; position: fixed; } "
            "100% { opacity: 1; } }</style>"
        )
        assert "@keyframes spin" in out
        assert "opacity:0" in out
        assert "position" not in out

    def test_font_face_survives_with_a_remote_font_neutralised(self) -> None:
        out = sanitize_email_html(
            '<style>@font-face { font-family: "Foo"; '
            "src: url(https://fonts.example/foo.woff2); }</style>"
        )
        assert "@font-face" in out
        assert "font-family" in out
        assert "fonts.example" not in out.split("data-x-stylesheet")[0]
        assert "data-x-stylesheet" in out

    def test_import_is_refused_whatever_it_targets(self) -> None:
        for prelude in ('url("https://evil.example/x.css")', 'url("data:text/css,x")'):
            out = sanitize_email_html(f"<style>@import {prelude}; p {{ color: red; }}</style>")
            assert "@import" not in out
            assert "color:red" in out

    def test_an_unknown_at_rule_is_dropped_by_default(self) -> None:
        """The at-rule allowlist is exactly that -- an allowlist. Anything
        not in it is denied, the same stance every other allowlist in this
        module already takes."""
        out = sanitize_email_html("<style>@page { margin: 1in; } p { color: red; }</style>")
        assert "@page" not in out
        assert "color:red" in out

    def test_escaping_declarations_are_dropped_inside_a_stylesheet_too(self) -> None:
        """The exact filter an inline style attribute gets, reused rather
        than reimplemented for a stylesheet's own rules."""
        out = sanitize_email_html(
            "<style>.overlay { position: fixed; top: 0; z-index: 999; color: red; }"
            "</style>"
        )
        assert "position" not in out
        assert "z-index" not in out
        assert "color:red" in out

    def test_a_remote_url_is_neutralised_and_the_original_preserved(self) -> None:
        out = sanitize_email_html(
            "<style>.box { background: url(https://tracker.example/p.gif); }</style>"
        )
        assert "url(about:blank)" in out
        assert "tracker.example" not in out.split("data-x-stylesheet")[0]
        assert "data-x-stylesheet" in out

    def test_a_host_rule_cannot_switch_off_its_own_containment(self) -> None:
        """contain: layout paint on :host is what confines a message that
        gets past the sanitizer at all -- a message's own rule targeting
        :host must never be able to switch that off, no allowlist
        involved."""
        out = sanitize_email_html(
            "<style>:host { contain: none !important; overflow: visible !important } "
            "p { color: red }</style>"
        )
        assert "contain" not in out
        assert "overflow" not in out
        assert "color:red" in out

    def test_host_context_and_root_are_refused_the_same_way(self) -> None:
        out = sanitize_email_html(
            "<style>:host-context(.dark) { contain: none } "
            ":root { overflow: visible } "
            "p { color: red }</style>"
        )
        assert "contain" not in out
        assert "overflow" not in out
        assert "color:red" in out

    def test_a_body_selector_is_left_alone(self) -> None:
        """The single most common pattern in real email CSS -- a body{}
        reset -- is not touched: neither html nor body is in ALLOWED_TAGS,
        so nh3 always unwraps a sender's own copy of either tag, and the
        isolated shadow root this stylesheet survives into has no html or
        body of its own for such a selector to match either way. Refusing
        it would be a pure usability cost for a selector that cannot
        reach anything."""
        out = sanitize_email_html("<style>body { color: red; margin: 0 }</style>")
        assert "color:red" in out
        assert "margin:0" in out

    @pytest.mark.parametrize("selector", [
        ":is(:host)", ":where(:host)", "p, :is(.a, :host)", ":is(:is(:root))",
        ":where(:host-context(.x))",
    ])
    def test_a_host_rule_inside_a_pseudo_class_argument_is_refused(self, selector: str) -> None:
        out = sanitize_email_html(
            f"<style>{selector} {{ contain: none }} p {{ color: red }}</style>"
        )
        assert "contain" not in out
        assert "color:red" in out

    def test_a_host_rule_hidden_behind_an_ordinary_selector_in_a_list_is_still_refused(
        self,
    ) -> None:
        """A selector list is one prelude -- the whole thing is refused
        even when an ordinary selector shares it with :host, rather than
        only the branch that would otherwise be found first."""
        out = sanitize_email_html("<style>.ok, :host { contain: none }</style>")
        assert "contain" not in out

    def test_a_hex_escaped_host_selector_is_still_caught(self) -> None:
        """Matched at the token level, after tinycss2 has already resolved
        the escape into a single ident value -- the same class of bypass
        _canonical_property_name's own tests close for declaration names
        (``p\\6fsition``), here for a selector instead. A CSS comment
        cannot hide inside an identifier's own characters the way it can
        between a name and its colon -- it splits the identifier into two
        separate tokens rather than merging into one, so it is not a
        comparable bypass for a selector name; the escape is."""
        out = sanitize_email_html(r"<style>:\68 ost { contain: none } p { color: red }</style>")
        assert "contain" not in out
        assert "color:red" in out

    def test_an_ordinary_class_selector_is_unaffected(self) -> None:
        out = sanitize_email_html("<style>.hostess { color: red }</style>")
        assert "color:red" in out

    def test_a_stylesheet_with_nothing_remote_carries_no_preserved_copy(self) -> None:
        out = sanitize_email_html("<style>p { color: blue; }</style>")
        assert "data-x-stylesheet" not in out

    def test_the_media_scoping_attribute_survives(self) -> None:
        out = sanitize_email_html(
            '<style media="(prefers-color-scheme: dark)">p { color: red; }</style>'
        )
        assert 'media="(prefers-color-scheme: dark)"' in out

    def test_multiple_style_blocks_are_each_sanitised_independently(self) -> None:
        out = sanitize_email_html(
            "<style>.a { position: fixed; color: red; }</style>"
            "<p>between</p>"
            "<style>.b { color: blue; }</style>"
        )
        assert "position" not in out
        assert "color:red" in out
        assert "<p>between</p>" in out
        assert "color:blue" in out

    def test_an_oversized_stylesheet_is_dropped_rather_than_parsed(self) -> None:
        from mail_verdict.core import sanitizer

        big = ".x { color: red; }" * (sanitizer.MAX_STYLESHEET_CHARS // 10)
        assert len(big) > sanitizer.MAX_STYLESHEET_CHARS
        out = sanitize_email_html(f"<style>{big}</style><p>ok</p>")
        assert "color:red" not in out
        assert "<p>ok</p>" in out

    def test_malformed_css_does_not_crash_and_yields_nothing_unsafe(self) -> None:
        out = sanitize_email_html("<style>not valid css {{{ }} }</style><p>ok</p>")
        assert "<p>ok</p>" in out

    def test_allowing_the_sender_does_not_revive_an_escaping_declaration(self) -> None:
        """The preserved original never had the escaping declaration in the
        first place -- restoring remote images must not bring it back."""
        from mail_verdict.core.image_sanitizer import restore_remote_images

        out = sanitize_email_html(
            "<style>.x { position: fixed; "
            "background: url(https://tracker.example/p.gif); }</style>"
        )
        assert "position" not in restore_remote_images(out)

    def test_a_blocked_stylesheet_counts_toward_has_blocked_images(self) -> None:
        from mail_verdict.core.image_sanitizer import strip_remote_images

        out = sanitize_email_html(
            "<style>.x { background: url(https://tracker.example/p.gif); }</style>"
        )
        _, has_blocked = strip_remote_images(out)
        assert has_blocked is True

    def test_allowing_the_sender_restores_the_stylesheets_own_remote_url(self) -> None:
        from mail_verdict.core.image_sanitizer import restore_remote_images

        out = sanitize_email_html(
            "<style>.x { background: url(https://tracker.example/p.gif); }</style>"
        )
        restored = restore_remote_images(out)
        assert "tracker.example" in restored
        assert "data-x-stylesheet" not in restored
        assert "about:blank" not in restored.split("</style>")[0]

    def test_allowing_the_sender_does_not_restore_a_non_http_scheme(self) -> None:
        """Consenting to a sender's remote fetches is not consent to a
        javascript: url reappearing in a rule -- the same scheme check an
        inline style's restoration already gets. javascript: matches
        neither an allowed local prefix nor the safe-scheme check, so it is
        neutralised at sanitize time and stays neutralised at restore
        time, the same as an inline style's."""
        from mail_verdict.core.image_sanitizer import restore_remote_images

        out = sanitize_email_html(
            "<style>.x { background: url(javascript:alert(1)); }</style>"
        )
        assert "javascript:" not in restore_remote_images(out)

    def test_the_legacy_html_comment_hiding_trick_does_not_hide_it_from_this_either(
        self,
    ) -> None:
        """<!-- and --> are ignored at the top of a stylesheet by every
        browser, and by tinycss2 the same way -- the rule inside still
        applies, so it belongs in the sanitised output."""
        out = sanitize_email_html("<style><!--\np { color: red; }\n--></style>")
        assert "color:red" in out

    def test_a_css_escape_that_decodes_to_a_closing_style_tag_drops_the_whole_block(
        self,
    ) -> None:
        """A <style> tag's content is never entity-decoded by a browser, so
        an HTML-escaped `</style` inside a CSS string is inert there -- but
        a CSS *escape* that decodes to the same literal characters
        reintroduces them the moment the sanitizer's own serialisation
        writes the parsed value back out as tag content, at a point nh3's
        real HTML parser never saw them contiguous. Nothing legitimate
        needs that literal text in an email's own styling."""
        out = sanitize_email_html(
            '<style>.x { content: "\\3c/style\\3e<script>alert(1)</script>"; }'
            "</style><p>ok</p>"
        )
        assert "<script>alert(1)</script>" not in out
        assert "<p>ok</p>" in out

    def test_the_same_escape_is_refused_inside_an_at_rule_selector_too(self) -> None:
        out = sanitize_email_html(
            '<style>[title="\\3c/style\\3e<script>alert(1)</script>"] '
            "{ color: red; }</style><p>ok</p>"
        )
        assert "<script>alert(1)</script>" not in out
        assert "<p>ok</p>" in out


class TestTheTwoAllowlistsAgree:
    """The server strips tags before the client ever sees them, and the
    client strips whatever survives that. So the two allowlists answer one
    question in two places and the stricter one silently wins -- a tag
    added to either alone changes nothing a person can observe, which is
    exactly why the divergence goes unnoticed. Derive the client's list
    from its own source rather than restating it here."""

    @staticmethod
    def _client_allowed_tags() -> set[str]:
        renderer = (
            Path(__file__).resolve().parents[2]
            / "ui"
            / "src"
            / "components"
            / "mail"
            / "email-renderer.tsx"
        )
        source = renderer.read_text(encoding="utf-8")
        marker = "ALLOWED_TAGS: ["
        start = source.index(marker) + len(marker)
        end = source.index("]", start)
        body = re.sub(r"//[^\n]*", "", source[start:end])
        return set(re.findall(r'"([a-z0-9]+)"', body))

    def test_neither_list_carries_a_tag_the_other_drops(self) -> None:
        client = self._client_allowed_tags()
        assert client, "could not read the client allowlist"
        assert ALLOWED_TAGS == client, (
            "server-only: "
            f"{sorted(ALLOWED_TAGS - client)}; client-only: {sorted(client - ALLOWED_TAGS)}"
        )

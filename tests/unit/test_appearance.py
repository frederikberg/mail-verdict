"""The adaptive body: the colour map, and each rewrite the server makes so
that a client can draw a mail light or dark with one variable. How the
result actually renders is the browser layer's (test_mail_rendering_ui.py);
these pin what the rewrite must never let through."""

from __future__ import annotations

import itertools
from html.parser import HTMLParser

import pytest
import tinycss2

from mail_verdict.core.appearance import adapt_body
from mail_verdict.core.dark_colours import (
    DARK_CANVAS,
    contrast,
    dark_counterpart,
    luminance,
    parse_legacy_colour,
)
from mail_verdict.core.image_sanitizer import restore_remote_images, strip_remote_images
from mail_verdict.core.sanitizer import sanitize_email_html


def _hex(value: str) -> tuple[int, int, int]:
    return (int(value[1:3], 16), int(value[3:5], 16), int(value[5:7], 16))


def _unit(rgb: tuple[int, int, int]) -> tuple[float, float, float]:
    return (rgb[0] / 255, rgb[1] / 255, rgb[2] / 255)


class TestColourMap:
    # The pairs the design was measured with on real mail.
    @pytest.mark.parametrize(("written", "counterpart"), [
        ("#ffffff", "#090909"), ("#f2f2f2", "#181818"), ("#909090", "#646464"),
        ("#767676", "#7d7d7d"), ("#444444", "#bbbbbb"), ("#18181b", "#e5e5e9"),
        ("#000000", "#f4f4f4"), ("#2563eb", "#4581ff"), ("#0000ee", "#96b9ff"),
        ("#c2410c", "#e15e32"), ("#ffcc00", "#3e3000"), ("#b8dcf5", "#113144"),
    ])
    def test_reference_pairs(self, written: str, counterpart: str) -> None:
        assert dark_counterpart(_hex(written)) == _hex(counterpart)

    def test_two_colours_readable_together_stay_readable_together(self) -> None:
        """Whichever of a pair is the text: the map does not know, and it
        must not need to. Only pairs whose lighter colour is light enough to
        be a darkened background count -- on a darker one the region is kept
        as written and nothing is mapped (above the knee the map compresses,
        so black on a mid-dark teal would lose contrast if it were)."""
        steps = (0, 51, 102, 153, 204, 255)
        palette = [(r, g, b) for r in steps for g in steps for b in steps]
        checked = 0
        for a, b in itertools.combinations(palette, 2):
            written = contrast(_unit(a), _unit(b))
            if written < 3 or max(luminance(_unit(a)), luminance(_unit(b))) < 0.30:
                continue
            checked += 1
            mapped = contrast(_unit(dark_counterpart(a)), _unit(dark_counterpart(b)))
            assert mapped >= 3, (a, b, written, mapped)
        assert checked > 1000

    def test_white_becomes_the_dark_canvas(self) -> None:
        assert contrast(_unit(dark_counterpart((255, 255, 255))), DARK_CANVAS) < 1.02

    @pytest.mark.parametrize(("value", "expected"), [
        ("#EEEEEE", (238, 238, 238)), ("#fff", (255, 255, 255)), ("navy", (0, 0, 128)),
        ("chucknorris", (192, 0, 0)), ("  #003366 ", (0, 51, 102)), ("transparent", None),
    ])
    def test_legacy_colour_attributes_read_as_a_browser_reads_them(
        self, value: str, expected: tuple[int, int, int] | None,
    ) -> None:
        assert parse_legacy_colour(value) == expected


class _Collected(HTMLParser):
    """Every declaration in an adaptive body, from style attributes and
    stylesheets alike, with the selector it sits under ("" for inline)."""

    def __init__(self) -> None:
        super().__init__()
        self.declarations: list[tuple[str, str, str]] = []
        self.stylesheets: list[str] = []
        self.classes: list[str] = []
        self._in_style = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._in_style = tag == "style"
        for name, value in attrs:
            if name == "style" and value:
                self._add("", tinycss2.parse_declaration_list(value))
            if name == "class" and value:
                self.classes.extend(value.split())

    def handle_endtag(self, tag: str) -> None:
        self._in_style = False

    def handle_data(self, data: str) -> None:
        if not self._in_style:
            return
        self.stylesheets.append(data)
        self._walk(tinycss2.parse_stylesheet(data, skip_whitespace=True, skip_comments=True), "")

    def _walk(self, rules: list[tinycss2.ast.Node], media: str) -> None:
        for rule in rules:
            if rule.type == "qualified-rule":
                selector = f"{media}{tinycss2.serialize(rule.prelude).strip()}"
                self._add(selector, tinycss2.parse_declaration_list(rule.content))
            elif rule.type == "at-rule" and rule.content is not None:
                prelude = f"@{rule.lower_at_keyword} {tinycss2.serialize(rule.prelude).strip()} "
                self._walk(tinycss2.parse_rule_list(rule.content, skip_whitespace=True), prelude)

    def _add(self, selector: str, nodes: list[tinycss2.ast.Node]) -> None:
        for node in nodes:
            if node.type == "declaration":
                value = tinycss2.serialize(node.value).strip()
                self.declarations.append((selector, node.name, value))


def _adapted(source: str, *, images: bool = False) -> _Collected:
    served = sanitize_email_html(source)
    served = restore_remote_images(served) if images else strip_remote_images(served)[0]
    collected = _Collected()
    collected.feed(adapt_body(served, source))
    return collected


def _sender_declarations(collected: _Collected) -> list[tuple[str, str, str]]:
    """Everything but the server's own default stylesheet."""
    return [d for d in collected.declarations if not d[0].startswith(":where(.mv-root)")]


class TestEveryColourIsPaired:
    def test_a_text_colour_becomes_the_inheritable_text_variable(self) -> None:
        collected = _adapted('<p style="color:#000000;background-color:transparent">x</p>')
        names = [(n, v) for _, n, v in _sender_declarations(collected)]
        assert ("--mv-c", "light-dark(#000000,#f4f4f4)") in names
        assert ("color", "var(--mv-c)") in names
        assert ("background-color", "transparent") in names

    @pytest.mark.parametrize("value", [
        "#336699", "rgb(51, 102, 153)", "hsl(210 50% 40%)", "steelblue",
        "oklch(0.5 0.1 250)", "lab(40 -5 -30)",
    ])
    def test_every_colour_syntax_is_paired(self, value: str) -> None:
        collected = _adapted(f'<div style="border:1px solid {value}">x</div>')
        [(_, _, border)] = [d for d in _sender_declarations(collected) if d[1] == "border"]
        assert border.startswith("1px solid light-dark(")

    def test_colours_inside_gradients_and_shadows_are_paired(self) -> None:
        collected = _adapted(
            '<div style="background:linear-gradient(#ffffff,#eeeeee);'
            'box-shadow:0 1px 2px #cccccc">x</div>'
        )
        values = " ".join(v for _, _, v in _sender_declarations(collected))
        assert values.count("light-dark(") == 3

    def test_a_word_is_a_colour_only_where_a_colour_can_stand(self) -> None:
        collected = _adapted('<div style="font-family:Tan, serif;animation-name:red">x</div>')
        values = " ".join(v for _, _, v in _sender_declarations(collected))
        assert "light-dark" not in values

    def test_a_senders_light_dark_keeps_only_its_light_half(self) -> None:
        collected = _adapted('<p style="color:light-dark(#111111, #ff0000)">x</p>')
        values = " ".join(v for _, _, v in _sender_declarations(collected))
        assert "#111111" in values
        assert "#ff0000" not in values


class TestNothingSteersTheScheme:
    """What a sender could use to show one thing in light and another in
    dark, or to reset the scheme the reader chose."""

    @pytest.mark.parametrize("declaration", [
        "color-scheme:dark", "colo\\72-scheme:dark", "--mv-flow:dark", "--mv-island:dark",
        "--MV-c:red", "all:unset", "mix-blend-mode:difference",
        "background-blend-mode:screen", "filter:invert(1)", "-webkit-filter:invert(1)",
        "-webkit-text-fill-color:transparent",
    ])
    def test_inline(self, declaration: str) -> None:
        collected = _adapted(f'<p style="{declaration};margin:0">x</p>')
        names = {n.lower() for _, n, _ in _sender_declarations(collected)}
        assert "margin" in names
        assert not names & {
            "color-scheme", "--mv-flow", "--mv-island", "--mv-c", "all", "mix-blend-mode",
            "background-blend-mode", "filter", "-webkit-filter", "-webkit-text-fill-color",
        }

    def test_in_a_stylesheet(self) -> None:
        collected = _adapted(
            "<style>* { color-scheme: dark !important; --mv-flow: dark }"
            " .x { all: revert; filter: invert(1); margin: 0 }</style><p class='x'>x</p>"
        )
        names = {n for _, n, _ in _sender_declarations(collected)}
        assert names == {"margin"}

    @pytest.mark.parametrize("source", [
        "<style>@media (prefers-color-scheme: dark) { p { color: #ffffff } }</style>",
        "<style>@media screen and (prefers-color-scheme: dark) { p { color: #ffffff } }</style>",
        "<style>@media ((prefers-color-scheme: dark)) { p { color: #ffffff } }</style>",
        "<style media='(prefers-color-scheme: dark)'>p { color: #ffffff }</style>",
        "<style>@supports (color: red) { @media (prefers-color-scheme: dark) "
        "{ p { color: #ffffff } } }</style>",
    ])
    def test_rules_for_dark_mode_only_are_dropped(self, source: str) -> None:
        collected = _adapted(source + "<p>x</p>")
        values = " ".join(v for _, _, v in _sender_declarations(collected))
        assert "#ffffff" not in values

    @pytest.mark.parametrize("source", [
        "<style>@media (prefers-color-scheme: light) { p { color: #123456 } }</style>",
        "<style>@media not (prefers-color-scheme: dark) { p { color: #123456 } }</style>",
        "<style media='(prefers-color-scheme: light)'>p { color: #123456 }</style>",
    ])
    def test_rules_for_light_mode_apply_whatever_the_system_prefers(self, source: str) -> None:
        collected = _adapted(source + "<p>x</p>")
        [sheet] = [s for s in collected.stylesheets if "123456" in s]
        assert "prefers-color-scheme" not in sheet

    def test_the_servers_class_names_cannot_be_borrowed(self) -> None:
        collected = _adapted('<div class="mv-root mv-body keep">x</div>')
        assert collected.classes.count("mv-root") == 1
        assert collected.classes.count("mv-body") == 1
        assert "keep" in collected.classes


class TestKeptRegions:
    """A block painting a dark or vivid background keeps the sender's colours
    in dark theme; a light, pale one follows the reader's scheme."""

    @pytest.mark.parametrize(("style", "scheme"), [
        ("background:#14213d", "var(--mv-island)"),
        ("background-color:#e11d48", "var(--mv-island)"),
        ("background:#f3f4f6", "var(--mv-flow)"),
        ("background:linear-gradient(135deg,#6d28d9,#db2777)", "var(--mv-island)"),
        ("background:linear-gradient(#ffffff,#f3f4f6)", "var(--mv-flow)"),
        ("background:#ffffff url(https://example.com/x.png) no-repeat", "var(--mv-flow)"),
    ])
    def test_by_its_own_background(self, style: str, scheme: str) -> None:
        collected = _adapted(f'<div style="{style};width:1px">x</div>')
        inline = [d for d in collected.declarations if d[0] == ""]
        assert ("", "color-scheme", scheme) in inline

    def test_no_background_means_no_region(self) -> None:
        collected = _adapted('<div style="color:#333333">x</div>')
        assert not [d for d in collected.declarations if d[0] == "" and d[1] == "color-scheme"]

    def test_a_blocked_image_is_judged_by_the_colour_under_it(self) -> None:
        source = (
            '<div style="background:#ffffff url(https://example.com/hero.jpg);'
            'background-size:cover">x</div>'
        )
        blocked = [d for d in _adapted(source).declarations if d[1] == "color-scheme"]
        loaded = [d for d in _adapted(source, images=True).declarations
                  if d[1] == "color-scheme"]
        assert ("", "color-scheme", "var(--mv-flow)") in blocked
        assert ("", "color-scheme", "var(--mv-island)") in loaded


class TestLegacyAttributes:
    def test_become_rules_a_senders_own_rule_still_beats(self) -> None:
        collected = _adapted(
            '<table bgcolor="#003366"><tr><td><font color="#FFFFFF">x</font></td></tr></table>'
        )
        selectors = {s for s, _, _ in collected.declarations}
        assert ':where([bgcolor="#003366" i])' in selectors
        assert ':where(font[color="#FFFFFF" i])' in selectors

    def test_a_hostile_attribute_value_cannot_close_the_stylesheet(self) -> None:
        source = '<table bgcolor="red&quot;]{}</style><img src=x onerror=alert(1)>"><tr><td>x'
        body = adapt_body(sanitize_email_html(source), source)

        class Tags(HTMLParser):
            seen: list[tuple[str, list[tuple[str, str | None]]]] = []

            def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                self.seen.append((tag, attrs))

        tags = Tags()
        tags.feed(body)
        assert [t for t, _ in tags.seen].count("style") == 1
        assert not [t for t, attrs in tags.seen if any(n.startswith("on") for n, _ in attrs)]


class TestThePageElement:
    """The sender's <body>, which sanitising unwraps, survives as a wrapper:
    its colours as zero-specificity rules, its style inline."""

    def test_its_colours_reach_the_wrapper(self) -> None:
        collected = _adapted(
            '<html><body bgcolor="#14213d" text="#ffffff" link="#8ecae6" class="news">'
            "<p>x</p></body></html>"
        )
        body = {(n, v) for s, n, v in collected.declarations if s == ":where(.mv-body)"}
        assert ("color-scheme", "var(--mv-island)") in body
        assert any(n == "--mv-c" and "#ffffff" in v for n, v in body)
        assert any(s == ":where(.mv-body) a" for s, _, _ in collected.declarations)
        assert "news" in collected.classes

    def test_its_style_is_filtered_like_any_other(self) -> None:
        collected = _adapted(
            '<body style="position:fixed;color-scheme:dark;'
            'background:url(https://tracker.example/p.gif)"><p>x</p></body>'
        )
        inline = " ".join(f"{n}:{v}" for s, n, v in collected.declarations if s == "")
        assert "position" not in inline
        assert "color-scheme:dark" not in inline
        assert "tracker.example" not in inline

    def test_body_and_html_selectors_reach_the_wrappers(self) -> None:
        collected = _adapted(
            "<style>body { margin: 0 } html body > p { padding: 0 } .body { top: 0 }"
            " #html { margin: 1px }</style><p>x</p>"
        )
        selectors = [s for s, _, _ in _sender_declarations(collected)]
        assert ".mv-body" in selectors
        assert ".mv-html .mv-body > p" in selectors
        assert "#html" in selectors


def test_text_is_carried_through_untouched() -> None:
    source = '<p>a &amp; b &lt;style="color:red"&gt; &copy;</p>'
    served = sanitize_email_html(source)
    body = adapt_body(served, source)
    assert 'a &amp; b &lt;style="color:red"&gt; \u00a9' in body

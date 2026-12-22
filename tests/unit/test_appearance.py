"""The adaptive body: the colour map, and each rewrite the server makes so
that a client can draw a mail light or dark with one variable. How the
result actually renders is the browser layer's (test_mail_rendering_ui.py);
these pin what the rewrite must never let through."""

from __future__ import annotations

import itertools
import re
from html.parser import HTMLParser

import pytest
import tinycss2

from mail_verdict.api.mails import _in_appearance
from mail_verdict.config import InfraConfig
from mail_verdict.core.appearance import AppearanceError, adapt_body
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


def _collect(body: str) -> _Collected:
    collected = _Collected()
    collected.feed(body)
    return collected


def _adapted(source: str, *, images: bool = False) -> _Collected:
    served = sanitize_email_html(source)
    served = restore_remote_images(served) if images else strip_remote_images(served)[0]
    return _collect(adapt_body(served, source))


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

    @pytest.mark.parametrize("declaration", [
        "animation:var(--mv-flow) 1s both", "grid-area:var(--mv-flow)",
        "display:if(style(--mv-flow: dark): none; else: block)", "--x:var(--mv-flow)",
        "width:calc(var(--mv-theme, 1px) * 2)", "color:var(--mv-c)",
    ])
    def test_a_value_reading_the_scheme_is_dropped(self, declaration: str) -> None:
        """The scheme is the value of the server's own properties; a sender
        reading it could show or hide content by scheme with no colour in
        sight."""
        collected = _adapted(f'<p style="{declaration};margin:0">x</p>')
        assert [(n, v) for _, n, v in _sender_declarations(collected)] == [("margin", "0")]

    def test_a_name_escaped_twice_does_not_survive_into_the_adaptive_body(self) -> None:
        source = (
            '<p style="a\\5c\\3b color-scheme\\5c\\3a dark\\5c\\3b position\\5c\\3a fixed:1;'
            'margin:0">x</p>'
        )
        body = adapt_body(sanitize_email_html(source), source)
        names = {n for _, n, _ in _sender_declarations(_collect(body))}
        assert names == {"margin"}, body

    @pytest.mark.parametrize("declaration", [
        "background:color(display-p3 1 1 1)", "background-color:rgb(calc(255) 255 255)",
        "color:rgba(9,9,11,var(--a))", "color:color(rec2020 0 0 0)",
        "--brand:hsl(var(--h) 50% 50%)", "border:1px solid lab(var(--l) 0 0)",
        "background-color:rgb(from red 255 255 255)",
    ])
    def test_a_colour_that_cannot_be_paired_is_dropped(self, declaration: str) -> None:
        """Left as written it would keep its light-view value in dark: a
        white box under text turned light, or dark text on the dark canvas."""
        collected = _adapted(f'<p style="{declaration};margin:0">x</p>')
        assert [(n, v) for _, n, v in _sender_declarations(collected)] == [("margin", "0")]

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


def _tokens(value: str) -> list[tinycss2.ast.Node]:
    """Every token of a value at any depth, read the way a browser reads it."""
    found: list[tinycss2.ast.Node] = []
    for node in tinycss2.parse_component_value_list(value):
        found.append(node)
        if node.type == "function":
            found.extend(_tokens(tinycss2.serialize(node.arguments)))
        elif node.type in ("() block", "[] block", "{} block"):
            found.extend(_tokens(tinycss2.serialize(node.content)))
    return found


class TestCommentsKeepTokensApart:
    """The sanitiser and this module read CSS with its comments dropped. Two
    tokens a comment held apart in the mail must still be two tokens in what
    the browser reads, or they form something no filter has seen."""

    @pytest.mark.parametrize("source", [
        "<style>.a{x://**/*} .b{font-family:\"*/} #t{position:fixed;"
        "background:url(https://tracker.example/z.gif)} :host{contain:none} .q{y:\"}</style>"
        "<p id=\"t\">x</p>",
        "<p style=\"x://**/*;font-family:'*/;position:fixed;"
        "background:url(https://tracker.example/i.gif);color-scheme:dark;z:'\">x</p>",
    ])
    def test_a_comment_cannot_open_where_none_was(self, source: str) -> None:
        collected = _adapted(source)
        declarations = _sender_declarations(collected)
        assert declarations, collected.stylesheets
        assert not [d for d in declarations if d[1] in ("position", "color-scheme")]
        assert not [d for d in declarations if ":host" in d[0]]
        assert not [
            t for _, _, v in declarations for t in _tokens(v)
            if t.type == "url" or (t.type == "function" and t.lower_name == "url")
        ]

    def test_a_blocked_image_stays_blocked(self) -> None:
        collected = _adapted('<p style="background:url/**/(https://tracker.example/t.gif)">x</p>')
        values = [v for _, _, v in _sender_declarations(collected)]
        assert values
        urls = [
            t for v in values for t in _tokens(v)
            if t.type == "url" or (t.type == "function" and t.lower_name == "url")
        ]
        assert urls == []

    def test_a_value_cannot_come_to_read_the_scheme(self) -> None:
        collected = _adapted(
            "<style>@keyframes dark{to{opacity:0}}</style>"
            '<p style="animation:var(--m/**/v-flow) 1s both">x</p>'
        )
        idents = [
            t.lower_value for _, n, v in _sender_declarations(collected) if n == "animation"
            for t in _tokens(v) if t.type == "ident"
        ]
        assert idents
        assert not [i for i in idents if i.startswith("--mv-")]

    def test_a_senders_light_dark_does_not_come_back(self) -> None:
        collected = _adapted('<p style="background-color:light-dark/**/(#000000,#ffffff)">x</p>')
        functions = [
            t for _, _, v in _sender_declarations(collected) for t in _tokens(v)
            if t.type == "function" and t.lower_name == "light-dark"
        ]
        assert functions
        nested = [
            f for f in functions
            if any(a.type == "function" and a.lower_name == "light-dark" for a in f.arguments)
        ]
        assert nested == []

    def test_a_query_cannot_come_to_ask_for_dark(self) -> None:
        collected = _adapted(
            "<style>@media (prefers-color-scheme: light) and (prefers-color-/**/scheme: dark)"
            "{p{color:#ffffff}}</style><p>x</p>"
        )
        assert collected.stylesheets
        features = [
            [t for t in block.content if t.type not in ("whitespace", "comment")]
            for sheet in collected.stylesheets
            for rule in tinycss2.parse_stylesheet(sheet, skip_comments=True)
            if rule.type == "at-rule"
            for block in rule.prelude if block.type == "() block"
        ]
        assert features
        assert not [
            f for f in features
            if len(f) == 3 and f[0].type == "ident" and f[0].lower_value == "prefers-color-scheme"
            and f[2].type == "ident" and f[2].lower_value == "dark"
        ]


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

    @pytest.mark.parametrize("style", [
        "background:transparent", "background-color:transparent", "background:none",
        "background-color:inherit", "background:var(--card)",
        "background-color:rgba(0,0,0,0.5)", "background:rgba(255, 255, 255, 0.25)",
        "background:linear-gradient(#14213d, transparent)",
    ])
    def test_a_background_that_does_not_paint_takes_the_scheme_beneath(
        self, style: str,
    ) -> None:
        """Otherwise a dark region's mark from a rule this declaration beat
        -- a class, a legacy bgcolor -- would still keep its text as written,
        dark over the dark canvas. A translucent colour shows what is beneath
        it, so it is no region of its own either."""
        collected = _adapted(f'<td bgcolor="#14213d"><div style="{style};width:1px">x</div></td>')
        inline = [d for d in collected.declarations if d[0] == ""]
        assert ("", "color-scheme", "inherit") in inline

    def test_a_rule_that_clears_the_background_outranks_the_one_that_set_it(self) -> None:
        collected = _adapted(
            "<style>.btn { background: #1a3c6e } .btn.link { background: transparent }"
            "</style><a class='btn link'>x</a>"
        )
        marks = {s: v for s, n, v in _sender_declarations(collected) if n == "color-scheme"}
        assert marks == {".btn": "var(--mv-island)", ".btn.link": "inherit"}

    def test_a_normal_declaration_does_not_unset_an_important_background(self) -> None:
        collected = _adapted(
            '<div style="background:#14213d !important;background:transparent">x</div>'
        )
        inline = [d for d in collected.declarations if d[0] == ""]
        assert ("", "color-scheme", "var(--mv-island)") in inline

    @pytest.mark.parametrize("clip", ["background-clip:text", "-webkit-background-clip:text"])
    def test_a_background_painted_into_the_text_is_no_region(self, clip: str) -> None:
        collected = _adapted(
            f'<h1 style="background:linear-gradient(#111111,#222222);{clip};'
            'color:transparent">x</h1>'
        )
        marks = [v for s, n, v in collected.declarations if s == "" and n == "color-scheme"]
        assert marks == ["inherit"]

    def test_an_image_over_nothing_gets_the_page_it_was_designed_on(self) -> None:
        """If the image never arrives, the text kept as written would sit on
        the dark canvas; a colour of the sender's own stays."""
        bare = _adapted(
            '<div style="background:url(https://example.com/hero.jpg) center / cover">x</div>',
            images=True,
        )
        coloured = _adapted(
            '<div style="background:#14213d url(https://example.com/hero.jpg) center / cover">'
            "x</div>",
            images=True,
        )
        assert ("", "background-color", "#ffffff") in bare.declarations
        assert not [d for d in coloured.declarations if d[1] == "background-color"]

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
    def test_become_rules_that_match_the_attribute_as_served(self) -> None:
        """The attribute is written back as the colour it parses to and the
        rule selects that form, however the sender padded or spelled it --
        a client sanitiser that trims attribute values must not be able to
        make the two disagree."""
        source = (
            '<table bgcolor=" #FFFFFF "><tr><td bgcolor="navy"><font color="#FFF">x</font>'
            '</td></tr></table>'
        )
        body = adapt_body(sanitize_email_html(source), source)
        markup = body[body.index("</style>"):]
        attributes = re.findall(r'\b(bgcolor|color)="([^"]*)"', markup)
        assert sorted(attributes) == [
            ("bgcolor", "#000080"), ("bgcolor", "#ffffff"), ("color", "#ffffff"),
        ]
        selectors = {s for s, _, _ in _collect(body).declarations}
        assert ':where([bgcolor="#ffffff"])' in selectors
        assert ':where([bgcolor="#000080"])' in selectors
        assert ':where(font[color="#ffffff"])' in selectors

    def test_an_attribute_that_paints_nothing_is_dropped(self) -> None:
        source = '<table bgcolor="transparent"><tr><td>x</td></tr></table>'
        assert "bgcolor" not in adapt_body(sanitize_email_html(source), source)

    @pytest.mark.parametrize("attribute", ["bgcolor", "color"])
    @pytest.mark.parametrize("character", [chr(c) for c in range(0x80)] + ["&#12;", "&quot;"])
    def test_no_attribute_value_reaches_the_stylesheet(
        self, attribute: str, character: str,
    ) -> None:
        """Whatever a sender writes in a legacy colour attribute, the server's
        stylesheet holds only rules this module generated: each selector is
        one of its own, and nothing else is declared."""
        tag = "font" if attribute == "color" else "td"
        source = (
            f'<table><tr><td><{tag} {attribute}="x{character}]){{}}#t{{position:fixed;'
            f'background:url(https://tracker.example/p.gif)}}.mv-root'
            f'{{--mv-flow:light}}[a={character}">x</{tag}></td></tr></table>'
        )
        body = adapt_body(sanitize_email_html(source), source)
        server_sheet = body[body.index("<style>") + 7:body.index("</style>")]
        rules = tinycss2.parse_stylesheet(server_sheet, skip_whitespace=True, skip_comments=True)
        generated = re.compile(
            r':where\((\.mv-root|\.mv-body|\[bgcolor="#[0-9a-f]{6}"\]|'
            r'font\[color="#[0-9a-f]{6}"\]|\[background\](:not\(\[bgcolor\]\))?)\)'
            r'( (a|blockquote|pre|hr|img))?'
        )
        for rule in rules:
            assert rule.type == "qualified-rule", server_sheet
            assert generated.fullmatch(tinycss2.serialize(rule.prelude).strip()), server_sheet
        assert "position" not in server_sheet
        assert "tracker.example" not in server_sheet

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


class TestBudget:
    """A crafted mail costs a bounded amount of work, then is served as
    written."""

    def test_too_many_distinct_colours(self) -> None:
        source = "".join(f'<b style="color:#{i:06x}">x</b>' for i in range(0, 600 * 997, 997))
        with pytest.raises(AppearanceError):
            adapt_body(sanitize_email_html(source), source)

    def test_an_output_far_larger_than_its_input(self) -> None:
        shadows = ",".join(["0 0 #000"] * 40)
        source = f'<p style="box-shadow:{shadows}">x</p>' * 400
        with pytest.raises(AppearanceError):
            adapt_body(sanitize_email_html(source), source)


class TestSizeLimit:
    """A body past the configured size is served as written, not recoloured."""

    @pytest.mark.asyncio
    async def test_a_large_body_is_served_plain_and_a_small_one_is_adapted(
        self, test_config: InfraConfig,
    ) -> None:
        small = '<p style="color:#333333">hello</p>'
        large = small * 400
        test_config.appearance.max_body_chars = len(large) + len(small)

        assert (await _in_appearance(large, large, "adaptive"))[1] == "adaptive"

        test_config.appearance.max_body_chars = len(large) - 1
        served, mode = await _in_appearance(large, large, "adaptive")
        assert (served, mode) == (large, "plain")
        # The source is parsed for its <body> tag, so it is held to the
        # same limit however small the sanitised body is.
        assert (await _in_appearance(small, large, "adaptive"))[1] == "plain"
        assert (await _in_appearance(small, small, "adaptive"))[1] == "adaptive"

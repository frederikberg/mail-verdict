"""
The adaptive body: one sanitised mail that a client can draw in light or in
dark by setting one CSS variable.

Every colour the sender declared becomes ``light-dark(written, counterpart)``
(see dark_colours.py for the counterpart). A block whose own background is
dark or vivid -- a navy band, a red button -- is a kept region: it sets its
colour scheme to light, so it and everything on it resolve to what the
sender wrote. Every other region follows the scheme the client chose. A
client sets ``--mv-flow: dark`` on the element around the body to get the
dark view; unset or ``light``, every value resolves to what the sender
wrote.

What would let a sender steer the scheme or defeat the derivation is
removed: their own ``color-scheme``, this module's ``--mv-*`` names,
``all``, blend modes, ``filter``, ``-webkit-text-fill-color``, their
``light-dark()`` (its light half is kept) and every rule that applies only
in dark mode. What a reader sees in dark is therefore a fixed function of
what they would see in light.

Runs on the body exactly as the reading routes return it -- sanitised, with
remote images blocked or restored -- because the image policy decides which
background images are really there, and a restored stylesheet or style
attribute replaces the blocked one wholesale. The sender's own ``<body>``
start tag, which the sanitiser drops, is read from the original source and
becomes a wrapper element; its values re-enter through the same
declaration filter as any other style.
"""

from __future__ import annotations

import html
from html.parser import HTMLParser

import tinycss2
from tinycss2 import color4
from tinycss2.ast import Declaration, FunctionBlock, IdentToken, LiteralToken, Node
from tinycss2.serializer import serialize_identifier

from mail_verdict.core.dark_colours import (
    OPAQUE_ALPHA,
    dark_counterpart,
    hex_colour,
    is_light_region,
    parse_legacy_colour,
    to_bytes,
    to_srgb,
)
from mail_verdict.core.sanitizer import (
    _canonical_property_name,
    _filter_declarations,
    _neutralize_remote_urls,
    _reintroduces_a_style_close_tag,
    _selector_escapes_containment,
)

# The server's own default colours, written once so every client draws the
# same defaults. :where() keeps them at zero specificity: anything a sender
# wrote wins over them, as it would over a browser's own defaults.
SERVER_STYLESHEET = (
    ":where(.mv-root){--mv-island:light;color-scheme:var(--mv-flow,light);"
    "--mv-c:light-dark(#18181b,#f4f4f5);color:var(--mv-c);"
    "background:light-dark(#ffffff,#09090b)}"
    ":where(.mv-root) a{--mv-c:light-dark(#2563eb,#7cb4fc);color:var(--mv-c)}"
    ":where(.mv-root) blockquote{--mv-c:light-dark(#71717a,#a1a1aa);color:var(--mv-c);"
    "border-left-color:light-dark(#d4d4d8,#3f3f46)}"
    ":where(.mv-root) pre{background:light-dark(#f4f4f5,#18181b)}"
    ":where(.mv-root) hr{border-top-color:light-dark(#e4e4e7,#27272a)}"
)

# Compared after _canonical_property_name has folded a vendor prefix away,
# so -webkit-filter goes with filter and -webkit-text-fill-color arrives as
# text-fill-color.
_REMOVED_PROPERTIES = frozenset({
    "color-scheme", "all", "mix-blend-mode", "background-blend-mode", "filter",
    "text-fill-color",
})
_RESERVED_PREFIX = "--mv-"
_RESERVED_CLASS_PREFIX = "mv-"

# Where a bare word can be a colour. Elsewhere a word such as `red` is an
# animation or font name; hex colours and colour functions are recognised in
# every property.
_COLOUR_PROPERTY_PREFIXES = ("background", "border", "outline", "column-rule")
_COLOUR_PROPERTIES = frozenset({
    "box-shadow", "text-shadow", "text-decoration", "text-emphasis", "fill", "stroke",
    "text-stroke",
})

# `color` values that mean "whatever the parent has": the text variable is
# then inherited and resolved again here, so it follows this element's own
# scheme rather than the parent's.
_INHERITING_COLOUR_KEYWORDS = frozenset({
    "inherit", "currentcolor", "unset", "revert", "revert-layer",
})

_ALWAYS_MATCHING_FEATURE = "(min-width:0px)"
_NEVER_MATCHING_FEATURE = "(max-width:0px)"


class AppearanceError(Exception):
    """A body that could not be adapted; the caller serves it as written."""


def _is_colour_property(name: str) -> bool:
    return (
        name.startswith("--")
        or name.endswith("color")
        or name.startswith(_COLOUR_PROPERTY_PREFIXES)
        or name in _COLOUR_PROPERTIES
    )


_Parsed = tuple[str, tuple[int, int, int], float]


def _parse_colour(node: Node, words_are_colours: bool) -> _Parsed | None:
    """(as written, sRGB bytes, alpha) when this one token is a colour the map
    can pair; None for anything else, `transparent` and system colours
    included -- those resolve against the scheme by themselves."""
    if node.type == "ident" and not words_are_colours:
        return None
    if node.type not in ("ident", "hash", "function"):
        return None
    parsed = color4.parse_color(node)
    if not isinstance(parsed, color4.Color):
        return None
    srgb = to_srgb(parsed)
    if srgb is None or srgb[1] <= 0:
        return None
    rgb, alpha = srgb
    return tinycss2.serialize([node]).strip(), to_bytes(rgb), alpha


def _paired(node: Node, words_are_colours: bool) -> str | None:
    colour = _parse_colour(node, words_are_colours)
    if colour is None:
        return None
    written, rgb, alpha = colour
    return f"light-dark({written},{hex_colour(dark_counterpart(rgb), alpha)})"


def _first_argument(arguments: list[Node]) -> list[Node]:
    """The arguments of a function up to its first top-level comma."""
    out: list[Node] = []
    for node in arguments:
        if node.type == "literal" and node.value == ",":
            break
        out.append(node)
    return out


def _rewrite_value(nodes: list[Node], words_are_colours: bool) -> str:
    """A declaration value with every colour in it paired, at any depth."""
    parts: list[str] = []
    for node in nodes:
        paired = _paired(node, words_are_colours)
        if paired is not None:
            parts.append(paired)
        elif node.type == "function" and node.lower_name == "light-dark":
            parts.append(_rewrite_value(_first_argument(node.arguments), words_are_colours))
        elif node.type == "function":
            inner = _rewrite_value(node.arguments, words_are_colours)
            parts.append(f"{serialize_identifier(node.name)}({inner})")
        elif node.type in ("() block", "[] block", "{} block"):
            opening = node.type[0]
            closing = {"(": ")", "[": "]", "{": "}"}[opening]
            parts.append(f"{opening}{_rewrite_value(node.content, words_are_colours)}{closing}")
        else:
            parts.append(tinycss2.serialize([node]))
    return "".join(parts)


def _significant(nodes: list[Node]) -> list[Node]:
    return [n for n in nodes if n.type not in ("whitespace", "comment")]


def _colours_in(nodes: list[Node]) -> list[tuple[tuple[int, int, int], float]]:
    """Every colour in a value, nested ones included."""
    found: list[tuple[tuple[int, int, int], float]] = []
    for node in nodes:
        colour = _parse_colour(node, True)
        if colour is not None:
            found.append((colour[1], colour[2]))
        elif node.type == "function":
            found.extend(_colours_in(node.arguments))
    return found


class _Background:
    """What one declaration block paints behind its content, from what it
    declares -- never from the surrounding markup."""

    def __init__(self) -> None:
        self.colour: tuple[tuple[int, int, int], float] | None = None
        self.colour_important = False
        self.image: str | None = None  # "url" or "gradient"
        self.gradient_light: bool | None = None
        self.image_important = False
        self.no_repeat = False
        self.covers = False

    def _read_layers(self, nodes: list[Node], important: bool, *, shorthand: bool) -> None:
        if shorthand:
            self.colour, self.image, self.gradient_light = None, None, None
            self.no_repeat, self.covers = False, False
        after_slash = False
        for node in _significant(nodes):
            if node.type == "literal" and node.value == ",":
                after_slash = False
            if node.type == "literal" and node.value == "/":
                after_slash = True
                continue
            if node.type == "url" or (node.type == "function" and node.lower_name == "url"):
                if node.type == "url":
                    url = node.value
                else:
                    strings = [a for a in node.arguments if a.type == "string"]
                    url = strings[0].value if strings else ""
                # The sanitiser blocks a remote image as url(about:blank):
                # nothing is drawn, so the block is judged by its colour.
                if not url.strip().lower().startswith("about:"):
                    self.image, self.image_important = "url", important
            elif node.type == "function" and node.lower_name.endswith("gradient"):
                stops = [rgb for rgb, alpha in _colours_in(node.arguments) if alpha >= OPAQUE_ALPHA]
                if stops and self.image != "url":
                    light = all(is_light_region(tuple(c / 255 for c in rgb)) for rgb in stops)  # type: ignore[arg-type]
                    self.gradient_light = light if self.gradient_light is None else (
                        self.gradient_light and light
                    )
                    self.image, self.image_important = "gradient", important
            elif node.type == "ident" and node.lower_value == "no-repeat":
                self.no_repeat = True
            elif node.type == "ident" and node.lower_value == "cover" and after_slash:
                self.covers = True
            elif node.type == "percentage" and node.value >= 100 and after_slash:
                self.covers = True
            elif shorthand:
                colour = _parse_colour(node, True)
                if colour is not None:
                    self.colour, self.colour_important = (colour[1], colour[2]), important

    def read(self, name: str, nodes: list[Node], important: bool) -> None:
        if name == "background":
            self._read_layers(nodes, important, shorthand=True)
        elif name == "background-image":
            self.image, self.gradient_light = None, None
            self._read_layers(nodes, important, shorthand=False)
        elif name == "background-color":
            values = _significant(nodes)
            colour = _parse_colour(values[0], True) if len(values) == 1 else None
            self.colour = (colour[1], colour[2]) if colour else None
            self.colour_important = important
        elif name == "background-repeat":
            self.no_repeat = any(
                n.type == "ident" and n.lower_value == "no-repeat" for n in nodes
            )
        elif name == "background-size":
            self.covers = any(
                (n.type == "ident" and n.lower_value == "cover")
                or (n.type == "percentage" and n.value >= 100)
                for n in nodes
            )

    def region(self) -> tuple[str, bool] | None:
        """("island" or "flow", importance), or None where the block paints
        no opaque background of its own."""
        if self.image == "url" and (not self.no_repeat or self.covers):
            return "island", self.image_important
        if self.image == "gradient" and self.gradient_light is not None:
            return ("flow" if self.gradient_light else "island"), self.image_important
        if self.colour is not None and self.colour[1] >= OPAQUE_ALPHA:
            rgb = tuple(c / 255 for c in self.colour[0])
            return ("flow" if is_light_region(rgb) else "island"), self.colour_important  # type: ignore[arg-type]
        return None


def _important(important: bool) -> str:
    return "!important" if important else ""


def adapt_declarations(declarations: list[Declaration]) -> str:
    """One declaration block -- a style attribute or a rule's body -- as the
    adaptive form of it, serialised."""
    out: list[str] = []
    background = _Background()
    declares_colour = False
    for decl in declarations:
        name = decl.name if decl.name.startswith("--") else decl.lower_name
        canonical = _canonical_property_name(name)
        if canonical in _REMOVED_PROPERTIES or decl.lower_name.startswith(_RESERVED_PREFIX):
            continue
        background.read(canonical, decl.value, decl.important)
        bang = _important(decl.important)
        if canonical == "color":
            values = _significant(decl.value)
            single = values[0] if len(values) == 1 else None
            if single is not None and single.type == "ident" and (
                single.lower_value in _INHERITING_COLOUR_KEYWORDS
            ):
                text = "inherit"
            elif single is not None and single.type == "ident" and single.lower_value == "initial":
                text = "canvastext"
            elif single is not None and single.type in ("ident", "hash", "function"):
                text = _rewrite_value([single], True)
            else:
                out.append(f"{name}:{tinycss2.serialize(decl.value).strip()}{bang}")
                continue
            declares_colour = True
            out.append(f"--mv-c:{text}{bang}")
            out.append(f"color:var(--mv-c){bang}")
            continue
        value = _rewrite_value(decl.value, _is_colour_property(canonical)).strip()
        out.append(f"{name}:{value}{bang}")

    region = background.region()
    if region is not None:
        kind, important = region
        scheme = "island" if kind == "island" else "flow"
        out.append(f"color-scheme:var(--mv-{scheme}){_important(important)}")
        if not declares_colour:
            out.append("color:var(--mv-c)")
    return ";".join(out)


def _adapt_style_text(style: str, *, block_remote: bool = False) -> str:
    declarations = _filter_declarations(
        tinycss2.parse_declaration_list(style, skip_comments=True, skip_whitespace=True)
    )
    if block_remote:
        for decl in declarations:
            _neutralize_remote_urls(decl.value)
    return adapt_declarations(declarations)


def _rewrite_selector(nodes: list[Node]) -> list[Node]:
    """`body` and `html` as type selectors become the wrappers that stand in
    for them; class names, ids and attribute names that merely read the same
    are left alone."""
    out: list[Node] = []
    previous: Node | None = None
    for node in nodes:
        if (
            node.type == "ident"
            and node.lower_value in ("body", "html")
            and not (
                previous is not None
                and previous.type == "literal"
                and previous.value in (".", ":", "::")
            )
        ):
            out.append(LiteralToken(node.source_line, node.source_column, "."))
            out.append(IdentToken(node.source_line, node.source_column, f"mv-{node.lower_value}"))
        elif node.type == "function":
            out.append(FunctionBlock(
                node.source_line, node.source_column, node.name, _rewrite_selector(node.arguments),
            ))
        else:
            out.append(node)
        previous = node
    return out


def _scheme_feature(node: Node) -> str | None:
    """`dark` or `light` for a `(prefers-color-scheme: …)` feature block."""
    if node.type != "() block":
        return None
    parts = _significant(node.content)
    if (
        len(parts) == 3
        and parts[0].type == "ident" and parts[0].lower_value == "prefers-color-scheme"
        and parts[1].type == "literal" and parts[1].value == ":"
        and parts[2].type == "ident" and parts[2].lower_value in ("dark", "light")
    ):
        return str(parts[2].lower_value)
    return None


def _contains_scheme(nodes: list[Node], scheme: str) -> bool:
    for node in nodes:
        if _scheme_feature(node) == scheme:
            return True
        if node.type in ("() block", "function") and _contains_scheme(
            node.content if node.type == "() block" else node.arguments, scheme,
        ):
            return True
    return False


def _contains_ident(nodes: list[Node], name: str) -> bool:
    for node in nodes:
        if node.type == "ident" and node.lower_value == name:
            return True
        if node.type == "() block" and _contains_ident(node.content, name):
            return True
        if node.type == "function" and _contains_ident(node.arguments, name):
            return True
    return False


def _answer_scheme_features(nodes: list[Node]) -> str:
    """The query with every colour-scheme feature answered as light."""
    parts: list[str] = []
    for node in nodes:
        scheme = _scheme_feature(node)
        if scheme is not None:
            parts.append(_ALWAYS_MATCHING_FEATURE if scheme == "light" else _NEVER_MATCHING_FEATURE)
        elif node.type == "() block":
            parts.append(f"({_answer_scheme_features(node.content)})")
        elif node.type == "function":
            parts.append(f"{serialize_identifier(node.name)}({_answer_scheme_features(node.arguments)})")
        else:
            parts.append(tinycss2.serialize([node]))
    return "".join(parts)


def adapt_media_query(nodes: list[Node]) -> str | None:
    """A media query list answered as the light scheme: a query that applies
    only in dark mode is removed, and None means nothing of the list is left.
    A list without a colour-scheme feature comes back as written."""
    queries: list[list[Node]] = [[]]
    for node in nodes:
        if node.type == "literal" and node.value == ",":
            queries.append([])
        else:
            queries[-1].append(node)
    if not any(_contains_scheme(q, "dark") or _contains_scheme(q, "light") for q in queries):
        return str(tinycss2.serialize(nodes)).strip()
    kept: list[str] = []
    for query in queries:
        # Without a `not` or an `or` anywhere, a query naming dark is a
        # conjunction that needs dark: it can never apply.
        conjunction = not _contains_ident(query, "not") and not _contains_ident(query, "or")
        if conjunction and _contains_scheme(query, "dark"):
            continue
        kept.append(_answer_scheme_features(query).strip())
    kept = [q for q in kept if q]
    return ", ".join(kept) if kept else None


def _adapt_rules(rules: list[Node], *, keyframes: bool = False) -> str:
    parts: list[str] = []
    for rule in rules:
        if rule.type == "qualified-rule":
            if keyframes:
                selector = tinycss2.serialize(rule.prelude).strip()
            else:
                if _selector_escapes_containment(rule.prelude):
                    continue
                selector = tinycss2.serialize(_rewrite_selector(rule.prelude)).strip()
            declarations = _filter_declarations(tinycss2.parse_declaration_list(
                rule.content, skip_comments=True, skip_whitespace=True,
            ))
            parts.append(f"{selector}{{{adapt_declarations(declarations)}}}")
        elif rule.type == "at-rule" and rule.content is not None:
            name = rule.lower_at_keyword
            prelude = tinycss2.serialize(rule.prelude).strip()
            if name == "media":
                answered = adapt_media_query(rule.prelude)
                if answered is None:
                    continue
                prelude = answered
            header = f"@{name} {prelude}" if prelude else f"@{name}"
            if name in ("media", "supports"):
                inner = tinycss2.parse_rule_list(
                    rule.content, skip_comments=True, skip_whitespace=True,
                )
                parts.append(f"{header}{{{_adapt_rules(inner)}}}")
            elif name.endswith("keyframes"):
                inner = tinycss2.parse_rule_list(
                    rule.content, skip_comments=True, skip_whitespace=True,
                )
                parts.append(f"{header}{{{_adapt_rules(inner, keyframes=True)}}}")
            else:
                parts.append(f"{header}{{{tinycss2.serialize(rule.content)}}}")
    return "".join(parts)


def adapt_stylesheet(css: str) -> str:
    """A sender's `<style>` block in adaptive form."""
    rules = tinycss2.parse_stylesheet(css, skip_comments=True, skip_whitespace=True)
    out = _adapt_rules(rules)
    return "" if _reintroduces_a_style_close_tag(out) else out


def _css_string(value: str) -> str:
    """A CSS string literal that can sit inside a `<style>` block."""
    escaped = (
        value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\a ")
        .replace("\r", "\\d ").replace("<", "\\3c ").replace(">", "\\3e ")
    )
    return f'"{escaped}"'


def _legacy_rule(selector: str, prop: str, rgb: tuple[int, int, int]) -> str:
    declarations = [
        node for node in tinycss2.parse_declaration_list(f"{prop}:{hex_colour(rgb)}")
        if node.type == "declaration"
    ]
    return f"{selector}{{{adapt_declarations(declarations)}}}"


def _attributes(attrs: list[tuple[str, str | None]]) -> str:
    return "".join(
        f" {name}" if value is None else f' {name}="{html.escape(value, quote=True)}"'
        for name, value in attrs
    )


def _without_reserved_classes(value: str) -> str:
    return " ".join(c for c in value.split() if not c.startswith(_RESERVED_CLASS_PREFIX))


class _Rewriter(HTMLParser):
    """Re-emits sanitised markup with every style attribute and stylesheet
    adapted and legacy colour attributes turned into zero-specificity rules.

    The input is sanitiser output, so every attribute is quoted and every
    text character that could start markup is escaped; tags this pass does
    not change are passed through as written.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.parts: list[str] = []
        self.legacy_rules: dict[str, str] = {}
        self.background_attribute = False
        self._style_attrs: list[tuple[str, str | None]] | None = None
        self._style_text: list[str] = []

    def _start(self, tag: str, attrs: list[tuple[str, str | None]]) -> str:
        changed = False
        out: list[tuple[str, str | None]] = []
        for name, value in attrs:
            if name == "style" and value is not None:
                value = _adapt_style_text(value)
                changed = True
                if not value:
                    continue
            elif name == "class" and value is not None:
                kept = _without_reserved_classes(value)
                if kept != value:
                    changed, value = True, kept
            elif name == "bgcolor" and value is not None:
                rgb = parse_legacy_colour(value)
                if rgb is not None:
                    selector = f":where([bgcolor={_css_string(value)} i])"
                    self.legacy_rules.setdefault(
                        selector, _legacy_rule(selector, "background-color", rgb),
                    )
            elif name == "color" and tag == "font" and value is not None:
                rgb = parse_legacy_colour(value)
                if rgb is not None:
                    selector = f":where(font[color={_css_string(value)} i])"
                    self.legacy_rules.setdefault(selector, _legacy_rule(selector, "color", rgb))
            elif name == "background" and value:
                self.background_attribute = True
            out.append((name, value))
        if not changed:
            return self.get_starttag_text() or f"<{tag}{_attributes(out)}>"
        return f"<{tag}{_attributes(out)}>"

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "style":
            self._style_attrs, self._style_text = attrs, []
            return
        self.parts.append(self._start(tag, attrs))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.parts.append(self._start(tag, attrs))

    def handle_endtag(self, tag: str) -> None:
        if tag == "style" and self._style_attrs is not None:
            self._emit_style()
            return
        self.parts.append(f"</{tag}>")

    def _emit_style(self) -> None:
        attrs = self._style_attrs or []
        css = "".join(self._style_text)
        self._style_attrs, self._style_text = None, []
        kept_attrs: list[tuple[str, str | None]] = []
        for name, value in attrs:
            if name == "media" and value is not None:
                answered = adapt_media_query(tinycss2.parse_component_value_list(value))
                if answered is None:
                    return
                value = answered
            kept_attrs.append((name, value))
        self.parts.append(f"<style{_attributes(kept_attrs)}>{adapt_stylesheet(css)}</style>")

    def handle_data(self, data: str) -> None:
        if self._style_attrs is not None:
            self._style_text.append(data)
        else:
            self.parts.append(data)

    def handle_entityref(self, name: str) -> None:
        self.parts.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self.parts.append(f"&#{name};")

    def handle_comment(self, data: str) -> None:
        # The sanitiser strips comments; anything resembling one is dropped
        # rather than reproduced.
        return

    def handle_decl(self, decl: str) -> None:
        return

    def handle_pi(self, data: str) -> None:
        return

    def unknown_decl(self, data: str) -> None:
        return


class _BodyFound(Exception):
    def __init__(self, attrs: list[tuple[str, str | None]]) -> None:
        super().__init__()
        self.attrs = attrs


class _BodyReader(HTMLParser):
    """Stops at the first `<body>` start tag and hands back its attributes.
    Reads attribute values only; nothing it sees is emitted as markup."""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "body":
            raise _BodyFound(attrs)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)


def _body_attributes(source_html: str) -> dict[str, str]:
    reader = _BodyReader(convert_charrefs=True)
    try:
        reader.feed(source_html)
        reader.close()
    except _BodyFound as found:
        out: dict[str, str] = {}
        for name, value in found.attrs:
            if value is not None and name not in out:
                out[name] = value
        return out
    return {}


def _body_wrapper(source_html: str, rules: list[str]) -> str:
    """The `<div class="mv-body">` start tag standing in for the sender's
    `<body>`; its legacy colours go into `rules` at zero specificity, as a
    browser would treat them, while its `style` stays inline."""
    attrs = _body_attributes(source_html)
    extra = _without_reserved_classes(attrs.get("class", ""))
    wrapper: list[tuple[str, str | None]] = [("class", f"mv-body {extra}".strip())]
    if attrs.get("id"):
        wrapper.append(("id", attrs["id"]))
    style = _adapt_style_text(attrs["style"], block_remote=True) if attrs.get("style") else ""
    if style:
        wrapper.append(("style", style))

    body_declarations: list[str] = []
    background = parse_legacy_colour(attrs["bgcolor"]) if attrs.get("bgcolor") else None
    if background is not None:
        body_declarations.append(f"background-color:{hex_colour(background)}")
    text = parse_legacy_colour(attrs["text"]) if attrs.get("text") else None
    if text is not None:
        body_declarations.append(f"color:{hex_colour(text)}")
    if body_declarations:
        declarations = [
            node for node in tinycss2.parse_declaration_list(";".join(body_declarations))
            if node.type == "declaration"
        ]
        rules.append(f":where(.mv-body){{{adapt_declarations(declarations)}}}")
    link = parse_legacy_colour(attrs["link"]) if attrs.get("link") else None
    if link is not None:
        rules.append(_legacy_rule(":where(.mv-body) a", "color", link))
    return f"<div{_attributes(wrapper)}>"


def adapt_body(sanitized_html: str, source_html: str) -> str:
    """The adaptive form of a body the reading routes are about to return.

    `sanitized_html` is the body as served (sanitised, images blocked or
    restored); `source_html` is the stored original, read only for its
    `<body>` start tag. Raises AppearanceError if the markup cannot be
    rewritten, so the caller can serve the body as written instead.
    """
    rewriter = _Rewriter()
    try:
        rewriter.feed(sanitized_html)
        rewriter.close()
        if rewriter._style_attrs is not None:
            # An unterminated <style> reaches its end of input as text.
            rewriter._emit_style()
        rules = list(rewriter.legacy_rules.values())
        if rewriter.background_attribute:
            rules.append(":where([background]){color-scheme:var(--mv-island);color:var(--mv-c)}")
        wrapper = _body_wrapper(source_html, rules)
    except Exception as exc:
        # A display transform: whatever it trips over, the body as written
        # is still there to serve.
        raise AppearanceError(str(exc)) from exc
    stylesheet = SERVER_STYLESHEET + "".join(rules)
    if _reintroduces_a_style_close_tag(stylesheet):
        raise AppearanceError("a generated rule would close its own stylesheet")
    return (
        f'<div class="mv-root mv-html"><style>{stylesheet}</style>'
        f"{wrapper}{''.join(rewriter.parts)}</div></div>"
    )

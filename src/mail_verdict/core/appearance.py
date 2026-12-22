"""
The adaptive body: one sanitised mail that a client can draw in light or in
dark by setting one CSS variable.

Every colour the sender declared becomes ``light-dark(written, counterpart)``
(see dark_colours.py for the counterpart). A block whose own background is
an opaque dark or vivid colour -- a navy band, a red button -- is a kept
region: it sets its colour scheme to light, so it and everything on it
resolve to what the sender wrote. A block that paints an opaque light, pale
background follows the scheme the client chose, and one that sets its
background to something that does not paint (transparent, translucent,
``none``) takes the scheme of whatever is beneath it. A client sets
``--mv-flow: dark`` on the element around the body to get the dark view;
unset or ``light``, every value resolves to what the sender wrote.

What would let a sender steer the scheme or defeat the derivation is
removed: their own ``color-scheme``, any declaration naming this module's
``--mv-*`` properties, ``all``, blend modes, ``filter``,
``-webkit-text-fill-color``, colours this module cannot convert, their
``light-dark()`` (its light half is kept) and every rule that applies only
in dark mode. Colours in a dark view are therefore a fixed function of the
colours in the light view; only an image behind text can still look
different in the two.

Runs on the body exactly as the reading routes return it -- sanitised, with
remote images blocked or restored -- because the image policy decides which
background images are really there, and a restored stylesheet or style
attribute replaces the blocked one wholesale. The sender's own ``<body>``
start tag, which the sanitiser drops, is read from the original source and
becomes a wrapper element; its values re-enter through the same
declaration filter as any other style.

A body that would cost more than a mail plausibly needs (too many distinct
colours, or an output much larger than its input) is refused with
AppearanceError, and the caller serves it as written.
"""

from __future__ import annotations

import html
from html.parser import HTMLParser

import tinycss2
from tinycss2 import color4
from tinycss2.ast import Declaration, FunctionBlock, IdentToken, LiteralToken, Node

from mail_verdict.core.dark_colours import (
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
    _parsed_declarations,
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
    # A logo or a headline drawn in dark ink on a transparent background
    # would vanish on the darkened page: a light halo that follows the
    # image's own shape keeps it readable. It resolves to nothing in the
    # light view and inside kept regions (their scheme is light), draws
    # nothing around fully transparent spacers, and gives photos a hairline
    # edge. A sender's own `filter` is removed, so this one always applies.
    ":where(.mv-root) img{filter:"
    "drop-shadow(0 0 1px light-dark(transparent,rgba(255,255,255,.85))) "
    "drop-shadow(0 0 2px light-dark(transparent,rgba(255,255,255,.45)))}"
)

# A mail with more distinct colours than this is a crafted one or a colour
# chart: each costs a search over the colour space, so past this the body is
# served as written.
MAX_DISTINCT_COLOURS = 500
# The adaptive form of a real mail is a fraction larger than the mail; an
# output past this many times its input (or past the floor, for a short
# mail) is refused rather than sent.
MAX_GROWTH = 3
GROWTH_FLOOR_CHARS = 65_536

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

# Functions that denote a colour by themselves. One this module cannot turn
# into sRGB (calc() or var() inside, a wide-gamut space) would stay unpaired
# and keep its light-view value in dark, so its declaration is dropped.
_COLOUR_FUNCTIONS = frozenset({
    "rgb", "rgba", "hsl", "hsla", "hwb", "lab", "lch", "oklab", "oklch", "color",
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


_RGB = tuple[int, int, int]


class _Pass:
    """The work of adapting one body: the colours paired so far and the
    style attributes already rewritten (a newsletter repeats the same few
    style strings thousands of times)."""

    def __init__(self) -> None:
        self.counterparts: dict[_RGB, _RGB] = {}
        self.styles: dict[tuple[str, bool], str] = {}

    def counterpart(self, rgb: _RGB) -> _RGB:
        """The dark counterpart of one colour, counted against the budget."""
        found = self.counterparts.get(rgb)
        if found is None:
            if len(self.counterparts) >= MAX_DISTINCT_COLOURS:
                raise AppearanceError("too many distinct colours")
            found = self.counterparts[rgb] = dark_counterpart(rgb)
        return found


def _is_colour_property(name: str) -> bool:
    return (
        name.startswith("--")
        or name.endswith("color")
        or name.startswith(_COLOUR_PROPERTY_PREFIXES)
        or name in _COLOUR_PROPERTIES
    )


_Parsed = tuple[str, _RGB, float]


def _read_colour(node: Node, words_are_colours: bool) -> _Parsed | None:
    """(as written, sRGB bytes, alpha) when this one token is a colour this
    module can convert, `transparent` included; None for anything else,
    system colours and `currentcolor` among them."""
    if node.type == "ident" and not words_are_colours:
        return None
    if node.type not in ("ident", "hash", "function"):
        return None
    parsed = color4.parse_color(node)
    if not isinstance(parsed, color4.Color):
        return None
    srgb = to_srgb(parsed)
    if srgb is None:
        return None
    rgb, alpha = srgb
    return tinycss2.serialize([node]).strip(), to_bytes(rgb), alpha


def _paired(node: Node, words_are_colours: bool, work: _Pass) -> str | None:
    """`light-dark()` of a colour and its counterpart; None for what is not
    a colour, and for a fully transparent one, which needs no pair."""
    colour = _read_colour(node, words_are_colours)
    if colour is None or colour[2] <= 0:
        return None
    written, rgb, alpha = colour
    return f"light-dark({written},{hex_colour(work.counterpart(rgb), alpha)})"


def _first_argument(arguments: list[Node]) -> list[Node]:
    """The arguments of a function up to its first top-level comma."""
    out: list[Node] = []
    for node in arguments:
        if node.type == "literal" and node.value == ",":
            break
        out.append(node)
    return out


def _rewritten(nodes: list[Node], words_are_colours: bool, work: _Pass) -> list[Node]:
    """A declaration value's tokens with every colour in it paired, at any
    depth. Tokens, not text: the serialiser keeps apart what the tokenizer
    read as separate tokens, which joining their texts would not."""
    out: list[Node] = []
    for node in nodes:
        paired = _paired(node, words_are_colours, work)
        if paired is not None:
            out.append(tinycss2.parse_one_component_value(paired))
        elif node.type == "function" and node.lower_name == "light-dark":
            out.extend(_rewritten(_first_argument(node.arguments), words_are_colours, work))
        elif node.type == "function":
            out.append(FunctionBlock(
                node.source_line, node.source_column, node.name,
                _rewritten(node.arguments, words_are_colours, work),
            ))
        elif node.type in ("() block", "[] block", "{} block"):
            out.append(type(node)(
                node.source_line, node.source_column,
                _rewritten(node.content, words_are_colours, work),
            ))
        else:
            out.append(node)
    return out


def _rewrite_value(nodes: list[Node], words_are_colours: bool, work: _Pass) -> str:
    """A declaration value with every colour in it paired, at any depth."""
    return str(tinycss2.serialize(_rewritten(nodes, words_are_colours, work)))


def _significant(nodes: list[Node]) -> list[Node]:
    return [n for n in nodes if n.type not in ("whitespace", "comment")]


def _children(node: Node) -> list[Node]:
    if node.type == "function":
        return list(node.arguments)
    if node.type in ("() block", "[] block", "{} block"):
        return list(node.content)
    return []


def _names_reserved(nodes: list[Node]) -> bool:
    """Whether a value refers to one of this module's `--mv-*` properties
    anywhere -- through var(), a style query or an alias. Their values are
    the scheme itself, and a declaration reading them could show or hide
    content by scheme without declaring a colour."""
    for node in nodes:
        if node.type == "ident" and node.lower_value.startswith(_RESERVED_PREFIX):
            return True
        if node.type == "function" and node.lower_name.startswith(_RESERVED_PREFIX):
            return True
        if _names_reserved(_children(node)):
            return True
    return False


def _has_unconvertible_colour(nodes: list[Node]) -> bool:
    """Whether a value holds a colour function that cannot be turned into
    sRGB, so it could not be paired. A relative colour (`rgb(from red 255
    255 255)`) is one: its result need not follow its origin."""
    for node in nodes:
        if node.type == "function" and node.lower_name in _COLOUR_FUNCTIONS:
            if _read_colour(node, True) is None:
                return True
        elif _has_unconvertible_colour(_children(node)):
            return True
    return False


def _colours_in(nodes: list[Node]) -> list[tuple[_RGB, float]]:
    """Every colour in a value, nested and transparent ones included."""
    found: list[tuple[_RGB, float]] = []
    for node in nodes:
        colour = _read_colour(node, True)
        if colour is not None:
            found.append((colour[1], colour[2]))
        elif node.type == "function":
            found.extend(_colours_in(node.arguments))
    return found


def _is_light(rgb: _RGB) -> bool:
    return is_light_region((rgb[0] / 255, rgb[1] / 255, rgb[2] / 255))


class _Background:
    """What one declaration block paints behind its content, from what it
    declares -- never from the surrounding markup.

    Declarations are read in order, the way the cascade reads one block: a
    later one replaces an earlier one, except that a normal declaration
    never replaces an `!important` one.
    """

    def __init__(self) -> None:
        # Whether the block sets its background colour at all, and to what;
        # None where what it sets paints nothing this module can name
        # (transparent, none, inherit, an unresolved var()).
        self.colour_set = False
        self.colour: tuple[_RGB, float] | None = None
        self.colour_important = False
        self.image: str | None = None  # "url" or "gradient"
        self.gradient_light: bool | None = None
        self.image_important = False
        self.no_repeat = False
        self.covers = False
        self.clip_text = False

    def _set_colour(self, colour: tuple[_RGB, float] | None, important: bool) -> None:
        if self.colour_important and not important:
            return
        self.colour_set, self.colour, self.colour_important = True, colour, important

    def _set_image(self, image: str | None, gradient_light: bool | None, important: bool) -> None:
        if self.image_important and not important:
            return
        self.image, self.gradient_light, self.image_important = image, gradient_light, important

    def _read_layers(self, nodes: list[Node], important: bool, *, shorthand: bool) -> None:
        image: str | None = None
        gradient_light: bool | None = None
        colour: tuple[_RGB, float] | None = None
        no_repeat = covers = clip_text = False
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
                    image = "url"
            elif node.type == "function" and node.lower_name.endswith("gradient"):
                stops = _colours_in(node.arguments)
                # A gradient with a see-through stop shows what is beneath
                # it, so only a fully opaque one is judged by its stops.
                if stops and image != "url":
                    opaque = all(alpha >= 1 for _, alpha in stops)
                    light = all(_is_light(rgb) for rgb, _ in stops)
                    if not opaque:
                        gradient_light = None
                    elif image == "gradient" and gradient_light is not None:
                        gradient_light = gradient_light and light
                    else:
                        gradient_light = light
                    image = "gradient"
            elif node.type == "ident" and node.lower_value == "no-repeat":
                no_repeat = True
            elif node.type == "ident" and node.lower_value == "text":
                clip_text = True
            elif node.type == "ident" and node.lower_value == "cover" and after_slash:
                covers = True
            elif node.type == "percentage" and node.value >= 100 and after_slash:
                covers = True
            elif shorthand:
                parsed = _read_colour(node, True)
                if parsed is not None:
                    colour = (parsed[1], parsed[2])
        self._set_image(image, gradient_light, important)
        if shorthand:
            # The shorthand resets every longhand it does not name: no colour
            # in it is a transparent background.
            self._set_colour(colour, important)
            if not (self.image_important and not important):
                self.no_repeat, self.covers, self.clip_text = no_repeat, covers, clip_text

    def read(self, name: str, nodes: list[Node], important: bool) -> None:
        if name == "background":
            self._read_layers(nodes, important, shorthand=True)
        elif name == "background-image":
            self._read_layers(nodes, important, shorthand=False)
        elif name == "background-color":
            values = _significant(nodes)
            parsed = _read_colour(values[0], True) if len(values) == 1 else None
            self._set_colour((parsed[1], parsed[2]) if parsed else None, important)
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
        elif name == "background-clip":
            self.clip_text = any(n.type == "ident" and n.lower_value == "text" for n in nodes)

    def region(self) -> tuple[str, bool] | None:
        """("island", "flow" or "inherit", importance), or None where the
        block says nothing about its background colour or image.

        island: an opaque dark or vivid background, or an image that covers
        the box, kept as written. flow: an opaque light, pale background,
        following the reader's scheme. inherit: a background that does not
        paint, which takes the scheme of whatever is beneath it -- without
        it, a losing rule's mark would still apply.
        """
        if self.clip_text:
            # Painted into the text only: nothing is behind the text.
            if self.colour_set or self.image is not None:
                return "inherit", self.colour_important or self.image_important
            return None
        if self.image == "url" and (not self.no_repeat or self.covers):
            return "island", self.image_important
        if self.image == "gradient" and self.gradient_light is not None:
            return ("flow" if self.gradient_light else "island"), self.image_important
        if self.colour_set:
            if self.colour is not None and self.colour[1] >= 1:
                kind = "flow" if _is_light(self.colour[0]) else "island"
                return kind, self.colour_important
            return "inherit", self.colour_important
        return None

    def needs_base(self) -> bool:
        """Whether this block is kept only for an image it lays over nothing:
        if the image never arrives, the text would sit as written over the
        dark canvas, so it gets the white page the image was designed on."""
        return (
            self.image == "url"
            and (not self.no_repeat or self.covers)
            and self.colour_set
            and self.colour is None
            and not self.clip_text
        )


def _important(important: bool) -> str:
    return "!important" if important else ""


def adapt_declarations(declarations: list[Declaration], work: _Pass) -> str:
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
        if _names_reserved(decl.value) or _has_unconvertible_colour(decl.value):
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
                text = _rewrite_value([single], True, work)
            else:
                out.append(f"{name}:{tinycss2.serialize(decl.value).strip()}{bang}")
                continue
            declares_colour = True
            out.append(f"--mv-c:{text}{bang}")
            out.append(f"color:var(--mv-c){bang}")
            continue
        value = _rewrite_value(decl.value, _is_colour_property(canonical), work).strip()
        out.append(f"{name}:{value}{bang}")

    region = background.region()
    if region is not None:
        kind, important = region
        if kind == "inherit":
            out.append(f"color-scheme:inherit{_important(important)}")
        else:
            out.append(f"color-scheme:var(--mv-{kind}){_important(important)}")
            if not declares_colour:
                out.append("color:var(--mv-c)")
        if background.needs_base():
            out.append(f"background-color:#ffffff{_important(background.image_important)}")
    return ";".join(out)


def _adapt_style_text(style: str, work: _Pass, *, block_remote: bool = False) -> str:
    key = (style, block_remote)
    done = work.styles.get(key)
    if done is not None:
        return done
    declarations = _parsed_declarations(style)
    if block_remote:
        for decl in declarations:
            _neutralize_remote_urls(decl.value)
    done = work.styles[key] = adapt_declarations(declarations, work)
    return done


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


def _answered(nodes: list[Node]) -> list[Node]:
    """A query's tokens with every colour-scheme feature answered as light,
    kept as tokens for the same reason as in _rewritten."""
    out: list[Node] = []
    for node in nodes:
        scheme = _scheme_feature(node)
        if scheme is not None:
            out.append(tinycss2.parse_one_component_value(
                _ALWAYS_MATCHING_FEATURE if scheme == "light" else _NEVER_MATCHING_FEATURE
            ))
        elif node.type == "() block":
            out.append(type(node)(node.source_line, node.source_column, _answered(node.content)))
        elif node.type == "function":
            out.append(FunctionBlock(
                node.source_line, node.source_column, node.name, _answered(node.arguments),
            ))
        else:
            out.append(node)
    return out


def _answer_scheme_features(nodes: list[Node]) -> str:
    """The query with every colour-scheme feature answered as light."""
    return str(tinycss2.serialize(_answered(nodes)))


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


def _adapt_rules(rules: list[Node], work: _Pass, *, keyframes: bool = False) -> str:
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
            parts.append(f"{selector}{{{adapt_declarations(declarations, work)}}}")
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
                parts.append(f"{header}{{{_adapt_rules(inner, work)}}}")
            elif name.endswith("keyframes"):
                inner = tinycss2.parse_rule_list(
                    rule.content, skip_comments=True, skip_whitespace=True,
                )
                parts.append(f"{header}{{{_adapt_rules(inner, work, keyframes=True)}}}")
            elif name == "font-face":
                parts.append(f"{header}{{{tinycss2.serialize(rule.content)}}}")
    return "".join(parts)


def adapt_stylesheet(css: str, work: _Pass) -> str:
    """A sender's `<style>` block in adaptive form."""
    rules = tinycss2.parse_stylesheet(css, skip_comments=True, skip_whitespace=True)
    out = _adapt_rules(rules, work)
    return "" if _reintroduces_a_style_close_tag(out) else out


def _legacy_rule(selector: str, prop: str, rgb: _RGB, work: _Pass) -> str:
    declarations = [
        node for node in tinycss2.parse_declaration_list(f"{prop}:{hex_colour(rgb)}")
        if node.type == "declaration"
    ]
    return f"{selector}{{{adapt_declarations(declarations, work)}}}"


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
    not change are passed through as written. A legacy colour attribute is
    written back as the colour it parses to, and only that canonical form
    is ever placed in a selector: what the browser paints from the
    attribute and what the rule matches are then the same by construction,
    and nothing the sender wrote reaches the stylesheet.
    """

    def __init__(self, work: _Pass) -> None:
        # Text arrives with its character references resolved and is escaped
        # again on the way out: one call per run of text rather than one per
        # reference, which a body of escaped `<` turns into millions.
        super().__init__(convert_charrefs=True)
        self.work = work
        self.parts: list[str] = []
        self.legacy_rules: dict[str, str] = {}
        self.background_attribute = False
        self._style_attrs: list[tuple[str, str | None]] | None = None
        self._style_text: list[str] = []

    def _legacy_colour(self, selector_for: str, prop: str, value: str) -> str | None:
        """The canonical `#rrggbb` of a legacy colour attribute, its rule
        recorded; None where a browser paints nothing from it."""
        rgb = parse_legacy_colour(value)
        if rgb is None:
            return None
        canonical = hex_colour(rgb)
        selector = selector_for.format(canonical)
        if selector not in self.legacy_rules:
            self.legacy_rules[selector] = _legacy_rule(selector, prop, rgb, self.work)
        return canonical

    def _start(self, tag: str, attrs: list[tuple[str, str | None]]) -> str:
        changed = False
        out: list[tuple[str, str | None]] = []
        for name, value in attrs:
            if name == "style" and value is not None:
                value = _adapt_style_text(value, self.work)
                changed = True
                if not value:
                    continue
            elif name == "class" and value is not None:
                kept = _without_reserved_classes(value)
                if kept != value:
                    changed, value = True, kept
            elif name == "bgcolor" and value is not None:
                changed = True
                value = self._legacy_colour(':where([bgcolor="{}"])', "background-color", value)
                if value is None:
                    continue
            elif name == "color" and tag == "font" and value is not None:
                changed = True
                value = self._legacy_colour(':where(font[color="{}"])', "color", value)
                if value is None:
                    continue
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
        self.parts.append(
            f"<style{_attributes(kept_attrs)}>{adapt_stylesheet(css, self.work)}</style>"
        )

    def handle_data(self, data: str) -> None:
        if self._style_attrs is not None:
            self._style_text.append(data)
        else:
            self.parts.append(html.escape(data, quote=False))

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


def _body_wrapper(source_html: str, rules: list[str], work: _Pass) -> str:
    """The `<div class="mv-body">` start tag standing in for the sender's
    `<body>`; its legacy colours go into `rules` at zero specificity, as a
    browser would treat them, while its `style` stays inline."""
    attrs = _body_attributes(source_html)
    extra = _without_reserved_classes(attrs.get("class", ""))
    wrapper: list[tuple[str, str | None]] = [("class", f"mv-body {extra}".strip())]
    if attrs.get("id"):
        wrapper.append(("id", attrs["id"]))
    style = (
        _adapt_style_text(attrs["style"], work, block_remote=True) if attrs.get("style") else ""
    )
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
        rules.append(f":where(.mv-body){{{adapt_declarations(declarations, work)}}}")
    link = parse_legacy_colour(attrs["link"]) if attrs.get("link") else None
    if link is not None:
        rules.append(_legacy_rule(":where(.mv-body) a", "color", link, work))
    return f"<div{_attributes(wrapper)}>"


def adapt_body(sanitized_html: str, source_html: str) -> str:
    """The adaptive form of a body the reading routes are about to return.

    `sanitized_html` is the body as served (sanitised, images blocked or
    restored); `source_html` is the stored original, read only for its
    `<body>` start tag. Raises AppearanceError if the markup cannot be
    rewritten, or would cost more than the budget above allows, so the
    caller can serve the body as written instead.
    """
    work = _Pass()
    rewriter = _Rewriter(work)
    try:
        rewriter.feed(sanitized_html)
        rewriter.close()
        if rewriter._style_attrs is not None:
            # An unterminated <style> reaches its end of input as text.
            rewriter._emit_style()
        rules = list(rewriter.legacy_rules.values())
        if rewriter.background_attribute:
            rules.append(":where([background]){color-scheme:var(--mv-island);color:var(--mv-c)}")
            rules.append(":where([background]:not([bgcolor])){background-color:#ffffff}")
        wrapper = _body_wrapper(source_html, rules, work)
    except AppearanceError:
        raise
    except Exception as exc:
        # A display transform: whatever it trips over, the body as written
        # is still there to serve.
        raise AppearanceError(str(exc)) from exc
    stylesheet = SERVER_STYLESHEET + "".join(rules)
    if _reintroduces_a_style_close_tag(stylesheet):
        raise AppearanceError("a generated rule would close its own stylesheet")
    body = (
        f'<div class="mv-root mv-html"><style>{stylesheet}</style>'
        f"{wrapper}{''.join(rewriter.parts)}</div></div>"
    )
    if len(body) > max(MAX_GROWTH * len(sanitized_html), GROWTH_FLOOR_CHARS):
        raise AppearanceError("the adaptive body would be too large")
    return body

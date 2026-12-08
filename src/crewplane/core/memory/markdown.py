"""Bounded CommonMark parsing and link semantics shared by recall and organization."""

import re
from collections.abc import Callable, Iterator, Mapping
from functools import partial
from html.parser import HTMLParser, attrfind_tolerant, tagfind_tolerant  # type: ignore[attr-defined]
from itertools import chain
from typing import TypedDict, cast, override

from markdown_it import MarkdownIt
from markdown_it.common.html_re import attribute
from markdown_it.rules_block import StateBlock, html_block
from markdown_it.rules_block.html_block import HTML_SEQUENCES
from markdown_it.rules_inline import StateInline, html_inline, image, link
from markdown_it.token import Token

from .markdown_css import css_url_spans
from .markdown_link_spans import (
    INLINE_DESTINATION_ERROR,
    mark_link_syntax,
    replace_verified_links,
)
from .markdown_uri import normalize_html_url, target_depends_on_source

MAX_EXPANDED_SECTION_BYTES = 32 * 1024**2
MAX_MARKDOWN_LINES = 65_536
MAX_INLINE_MARKUP = 131_072
_MAX_TAG_ATTRIBUTES = 4_096
_OVERSIZED_OPEN_TAG = re.compile(
    rf"<[A-Za-z][A-Za-z0-9-]*(?>{attribute}){{{_MAX_TAG_ATTRIBUTES + 1}}}"
)
_HTML_ATTRIBUTE_LIMIT = "Canonical Markdown exceeds the per-tag HTML attribute limit."
_POSSIBLE_REFERENCE = re.compile(r"(?<!\\)\[[^\]\r\n]+\](?!\()")

type BlockStructure = tuple[str, bool, str | tuple[tuple[str, str], ...]]


class SectionBudgetExceeded(ValueError):
    """Markdown preparation or expansion exceeded a resource bound."""


def check_expansion(size: int, remaining: int) -> None:
    """Reject a byte charge exceeding the remaining expansion budget."""
    if size > remaining:
        raise SectionBudgetExceeded(
            "Expanded Markdown sections exceed the 32 MiB preparation budget."
        )


class ReferenceDefinition(TypedDict):
    """Parsed reference destination, title and source line range."""

    href: str
    title: str
    map: list[int]


def reference_definitions(env: dict[str, object]) -> dict[str, ReferenceDefinition]:
    """Read the parser's reference table, or an empty mapping if absent."""
    return cast(dict[str, ReferenceDefinition], env.get("references", {}))


def reference_labels(token: Token) -> Iterator[str]:
    """Yield resolved link and image reference labels, including inline children."""
    if token.type in {"link_open", "image"} and "label" in token.meta:
        yield token.meta["label"]
    for child in token.children or ():
        yield from reference_labels(child)


def reference_bindings(
    text: str,
    line_offset: int = 0,
    inherited: dict[str, ReferenceDefinition] | None = None,
) -> Iterator[tuple[int, str, str, str]]:
    """Yield the bindings actually used in a document, in source order."""
    env: dict[str, object] = {"references": inherited.copy()} if inherited else {}
    blocks = parse_markdown(text, env)
    definitions = reference_definitions(env)
    if not definitions:
        return
    for token in blocks:
        if token.type == "inline" and token.map is not None:
            for label in reference_labels(token):
                ref = definitions[label]
                yield token.map[0] + line_offset, label, ref["href"], ref["title"]


def excerpt_reference_definitions(source: str, quote: str, max_bytes: int) -> str:
    """Keep the source definitions used by a partial evidence quote."""
    if quote == source or "[" not in quote or "]:" not in source:
        return ""
    env: dict[str, object] = {}
    parse_markdown(source, env, blocks_only=True)
    definitions = reference_definitions(env)
    bindings = {
        label: (href, title)
        for _, label, href, title in reference_bindings(quote, inherited=definitions)
        if label in definitions
    }
    size = sum(
        len(label.encode()) + len("[]: \n") + reference_target_size(href, title)
        for label, (href, title) in bindings.items()
    )
    if size > max_bytes:
        raise SectionBudgetExceeded(
            "Quote references exceed the evidence packet limit."
        )
    return "".join(
        f"[{label}]: {reference_target(href, title)}\n"
        for label, (href, title) in bindings.items()
    )


def reference_target(destination: str, title: str) -> str:
    """Escape a destination and optional title for a CommonMark definition."""
    href = destination.replace("&", "&amp;")
    escaped = (
        title.replace("&", "&amp;")
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "&#10;")
    )
    return f"<{href}>" + (f' "{escaped}"' if title else "")


def reference_target_size(destination: str, title: str) -> int:
    """Count the emitted UTF-8 bytes without rendering the reference target."""
    size = (
        2
        + (len(destination) if destination.isascii() else len(destination.encode()))
        + 4 * destination.count("&")
    )
    if title:
        size += (
            3
            + len(title.encode())
            + 4 * (title.count("&") + title.count("\n"))
            + title.count("\\")
            + title.count('"')
        )
    return size


def markdown_lines(text: str) -> list[str]:
    """Split Markdown on LF, CRLF or CR while keeping the original delimiters."""
    return re.findall(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+$", text)


def parse_markdown(
    text: str,
    env: dict[str, object] | None = None,
    inline_definitions: bool = False,
    map_link_destinations: bool = False,
    blocks_only: bool = False,
) -> list[Token]:
    """Parse bounded CommonMark, collecting definitions in an optional environment.

    An environment also enables labels on reference-use tokens. Blocks-only
    mode runs normalization and block rules without inline tokenization.
    """
    # Check before markdown-it allocates a token graph for dense documents.
    if text.count("\n") + text.count("\r") - text.count("\r\n") >= MAX_MARKDOWN_LINES:
        raise SectionBudgetExceeded(
            "Canonical Markdown exceeds the per-file line limit."
        )
    if sum(text.count(marker) for marker in "*_[`<~\\&") > MAX_INLINE_MARKUP:
        raise SectionBudgetExceeded(
            "Canonical Markdown exceeds the per-file inline markup limit."
        )
    parser = bounded_markdown_parser(
        {
            "store_labels": env is not None,
            "inline_definitions": inline_definitions,
            "map_link_destinations": map_link_destinations,
        }
    )
    if blocks_only:
        parser.core.ruler.enableOnly(["normalize", "block"])
        return parser.parse(text, env)
    blocks = parser.parse(text, env)
    if "<" in text:
        _validate_html_attributes(blocks)
    return blocks


def bounded_markdown_parser(options: Mapping[str, object]) -> MarkdownIt:
    """Build a CommonMark parser with HTML guards and optional link-span hooks."""
    parser = MarkdownIt("commonmark", options)
    parser.inline.ruler.at("html_inline", bounded_html_inline)
    if options.get("map_link_destinations"):
        parser.inline.ruler.at("link", partial(mark_link_syntax, link, "link_open"))
        parser.inline.ruler.at("image", partial(mark_link_syntax, image, "image"))
    parser.block.ruler.at(
        "html_block",
        _bounded_html_block,
        {"alt": ["paragraph", "reference", "blockquote"]},
    )
    return parser


def _guard_html_open_tag(source: str, start: int, end: int) -> None:
    # CommonMark's repeated attribute matcher otherwise allocates before tokenization.
    if end - start > _MAX_TAG_ATTRIBUTES * 2 and _OVERSIZED_OPEN_TAG.match(
        source, start, end
    ):
        raise SectionBudgetExceeded(_HTML_ATTRIBUTE_LIMIT)


def bounded_html_inline(state: StateInline, silent: bool) -> bool:
    """Guard inline HTML before allocation, marking source offsets outside probes."""
    if state.pos + 2 < state.posMax:
        _guard_html_open_tag(state.src, state.pos, len(state.src))
    start = state.pos
    if not html_inline(state, silent):
        return False
    if not silent and state.md.options.get("map_link_destinations"):
        state.tokens[-1].meta["source_start"] = start
    return True


def _bounded_html_block(
    state: StateBlock, start_line: int, end_line: int, silent: bool
) -> bool:
    if state.is_code_block(start_line) or not state.md.options.get("html"):
        return False
    start = state.bMarks[start_line] + state.tShift[start_line]
    end = state.eMarks[start_line]
    if state.src[start] != "<":
        return False
    if silent:
        # Only paragraph terminators participate in probing. Type 7 can be inline code.
        line = state.src[start:end]
        return any(
            opener.search(line)
            for opener, _, interrupts in HTML_SEQUENCES
            if interrupts
        )
    _guard_html_open_tag(state.src, start, end)
    return html_block(state, start_line, end_line, silent)


class BoundedHTMLParser(HTMLParser):
    """Reject oversized HTML attribute lists before the standard parser allocates."""

    @override
    def parse_starttag(self, start: int) -> int:
        """Validate the raw tag, then dispatch through the standard callbacks."""
        # Use HTMLParser's tolerant scanner before it materializes attribute tuples.
        raw = self.rawdata
        tag = tagfind_tolerant.match(raw, start + 1)
        assert tag is not None
        cursor = tag.end()
        count = 0
        while attribute := attrfind_tolerant.match(raw, cursor):
            count += 1
            if count > _MAX_TAG_ATTRIBUTES:
                raise SectionBudgetExceeded(_HTML_ATTRIBUTE_LIMIT)
            cursor = attribute.end()
        return super().parse_starttag(start)


def _validate_html_attributes(blocks: list[Token]) -> None:
    _parse_html_tokens(blocks, BoundedHTMLParser())


def _parse_html_tokens(blocks: list[Token], parser: BoundedHTMLParser) -> None:
    for block in blocks:
        for token in chain((block,), block.children or ()):
            if token.type in {"html_block", "html_inline"}:
                parser.feed(token.content)
                parser.close()
                parser.reset()


def check_css_relocation(target: str, directory_changed: bool = True) -> None:
    """Reject inline CSS destinations that depend on the original document."""
    if target_depends_on_source(target, directory_changed):
        raise ValueError("An inline CSS destination cannot be safely relocated.")


class _RelativeHTMLLinkGuard(BoundedHTMLParser):
    def __init__(
        self,
        supported: Mapping[str, set[str]] | None = None,
        directory_changed: bool = True,
        check_css: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__()
        self.supported = supported or {}
        self.directory_changed = directory_changed
        self.check_css = check_css

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Reject destinations outside the caller's supported HTML mappings."""
        if tag == "style" and self.check_css is not None:
            raise ValueError("An embedded stylesheet cannot be safely relocated.")
        if tag == "form" and all(name != "action" for name, _ in attrs):
            raise ValueError("An HTML form without an action submits to its document.")
        supported = self.supported.get(tag, ())
        for name, value in attrs:
            if name in supported:
                continue
            target = value or ""
            # A srcset contains a list of targets with its own URL syntax.
            url_attribute = name in {"href", "src", "xlink:href", "cite"} or (
                (tag, name)
                in {
                    ("object", "data"),
                    ("video", "poster"),
                    ("form", "action"),
                    ("button", "formaction"),
                    ("input", "formaction"),
                }
            )
            if (name == "srcset" and target) or (
                url_attribute
                and target_depends_on_source(target, self.directory_changed)
            ):
                raise ValueError(f"An HTML link in <{tag}> cannot be safely relocated.")
            if name == "style" and self.check_css is not None:
                for url in css_url_spans(target):
                    self.check_css(normalize_html_url(url.value))


def validate_html_relocation(
    blocks: list[Token], supported: Mapping[str, set[str]], directory_changed: bool
) -> None:
    """Validate remaining HTML and CSS links before moving the document."""
    _parse_html_tokens(
        blocks,
        _RelativeHTMLLinkGuard(
            supported,
            directory_changed,
            partial(check_css_relocation, directory_changed=directory_changed),
        ),
    )


def map_markdown_links(
    text: str,
    replace_link: Callable[[str, str], str],
    reject_unresolved_references: bool = False,
    reference_unchanged: Callable[[str], bool] | None = None,
    reference_context: dict[str, ReferenceDefinition] | None = None,
    check_css: Callable[[str], None] | None = None,
    mapped_html: Mapping[str, set[str]] | None = None,
    block_structure: list[BlockStructure] | None = None,
) -> str:
    """Map verified inline destination prefixes, leaving link titles in place.

    Unmodified source ranges retain their original line delimiters.
    The replacement callback and optional definition omission can change delimiters.

    Without a reference context, definitions must be accepted by reference_unchanged.
    With a context, use its definitions during parsing and omit used local definitions.
    """
    if "[" not in text and "<" not in text:
        return text
    env: dict[str, object] = (
        {"references": reference_context.copy()}
        if reference_context is not None
        else {}
    )
    blocks = parse_markdown(
        text,
        env,
        inline_definitions=reference_context is not None,
        map_link_destinations=True,
    )
    if reference_context is None and any(
        reference_unchanged is None or not reference_unchanged(ref["href"])
        for ref in reference_definitions(env).values()
    ):
        raise ValueError("A reference link destination cannot be safely relocated.")
    lines = markdown_lines(text)
    replacements: dict[int, tuple[int, str]] = {}
    html = _RelativeHTMLLinkGuard(mapped_html, check_css=check_css)
    for token in blocks:
        if block_structure is not None and token.type != "definition":
            block_structure.append(_link_block_structure(token))
        replacement = _token_link_replacement(
            token, lines, html, replace_link, reject_unresolved_references
        )
        if replacement is not None:
            first_line, last_line, content = replacement
            replacements[first_line] = (last_line, content)

    if reference_context is not None:
        _omit_used_definitions(blocks, lines)
    return _assemble_link_replacements(lines, replacements)


def _link_block_structure(token: Token) -> BlockStructure:
    content = (
        tuple((child.type, child.content) for child in token.children or ())
        if token.type == "inline"
        else token.content
    )
    return token.type, token.hidden, content


def _token_link_replacement(
    token: Token,
    lines: list[str],
    html: _RelativeHTMLLinkGuard,
    replace_link: Callable[[str, str], str],
    reject_unresolved_references: bool,
) -> tuple[int, int, str] | None:
    if token.type == "html_block":
        html.feed(token.content)
    if token.type != "inline" or token.map is None:
        return None
    children = token.children or ()
    for child in children:
        if child.type == "html_inline":
            html.feed(child.content)
    if reject_unresolved_references and any(
        child.type == "text" and _POSSIBLE_REFERENCE.search(child.content)
        for child in children
    ):
        raise ValueError("A possible reference depends on its source document.")
    links = [
        child
        for child in children
        if child.type in {"link_open", "image"} and "label" not in child.meta
    ]
    if not links:
        return None
    first_line, last_line = token.map
    markup = "".join(lines[first_line:last_line])
    if (
        any(child.type == "code_inline" and "](" in child.content for child in children)
        or any(child.meta.get("escaped_link") for child in children)
        or "](#)" in markup
    ):
        raise ValueError(INLINE_DESTINATION_ERROR)
    content = "".join(
        replace_verified_links(token.content, links, markup, replace_link)
    )
    return first_line, last_line, content


def _assemble_link_replacements(
    lines: list[str], replacements: dict[int, tuple[int, str]]
) -> str:
    chunks = []
    cursor = 0
    for first_line, (last_line, replacement) in replacements.items():
        chunks.extend(lines[cursor:first_line])
        chunks.append(replacement)
        cursor = last_line
    chunks.extend(lines[cursor:])
    return "".join(chunks)


def _omit_used_definitions(blocks: list[Token], lines: list[str]) -> None:
    used = {label for token in blocks for label in reference_labels(token)}
    for token in blocks:
        if (
            token.type != "definition"
            or token.map is None
            or token.meta["id"] not in used
        ):
            continue
        first, end = token.map
        prefix = lines[first].partition("[")[0]
        lines[first:end] = [""] * (end - first)
        if prefix.strip(" \t>"):  # A definition can share its line with a list marker.
            lines[first] = prefix + "\n"
        elif first and end < len(lines) and not (lines[first - 1] + lines[end]).strip():
            lines[end] = ""

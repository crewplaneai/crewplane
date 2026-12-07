"""Bounded CommonMark parsing and link semantics shared by recall and organization."""

import re
from collections.abc import Callable, Iterator, Mapping
from functools import partial
from html.parser import HTMLParser, attrfind_tolerant, tagfind_tolerant  # type: ignore[attr-defined]
from itertools import chain, zip_longest
from typing import TypedDict, cast

from markdown_it import MarkdownIt
from markdown_it.common.html_re import attribute
from markdown_it.helpers import parseLinkDestination
from markdown_it.rules_block import StateBlock, html_block
from markdown_it.rules_block.html_block import HTML_SEQUENCES
from markdown_it.rules_inline import StateInline, html_inline, image, link
from markdown_it.token import Token

from .markdown_css import css_url_spans
from .markdown_uri import normalize_html_url, target_depends_on_source

MAX_EXPANDED_SECTION_BYTES = 32 * 1024**2
MAX_MARKDOWN_LINES = 65_536
MAX_INLINE_MARKUP = 131_072
_MAX_TAG_ATTRIBUTES = 4_096
_OVERSIZED_OPEN_TAG = re.compile(
    rf"<[A-Za-z][A-Za-z0-9-]*(?>{attribute}){{{_MAX_TAG_ATTRIBUTES + 1}}}"
)
_HTML_ATTRIBUTE_LIMIT = "Canonical Markdown exceeds the per-tag HTML attribute limit."
_INLINE_LINK_PREFIX = re.compile(r"\]\([ \t\r\n]*(?=[^\s)])")
_POSSIBLE_REFERENCE = re.compile(r"(?<!\\)\[[^\]\r\n]+\](?!\()")

type BlockStructure = tuple[str, bool, str | tuple[tuple[str, str], ...]]


class SectionBudgetExceeded(ValueError):
    pass


def check_expansion(size: int, remaining: int) -> None:
    if size > remaining:
        raise SectionBudgetExceeded(
            "Expanded Markdown sections exceed the 32 MiB preparation budget."
        )


class ReferenceDefinition(TypedDict):
    href: str
    title: str
    map: list[int]


def reference_definitions(env: dict[str, object]) -> dict[str, ReferenceDefinition]:
    return cast(dict[str, ReferenceDefinition], env.get("references", {}))


def reference_labels(token: Token) -> Iterator[str]:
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
    href = destination.replace("&", "&amp;")
    escaped = (
        title.replace("&", "&amp;")
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "&#10;")
    )
    return f"<{href}>" + (f' "{escaped}"' if title else "")


def reference_target_size(destination: str, title: str) -> int:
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
    return re.findall(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+$", text)


def parse_markdown(
    text: str,
    env: dict[str, object] | None = None,
    inline_definitions: bool = False,
    map_link_destinations: bool = False,
    blocks_only: bool = False,
) -> list[Token]:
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
    parser = MarkdownIt("commonmark", options)
    parser.inline.ruler.at("html_inline", bounded_html_inline)
    if options.get("map_link_destinations"):
        parser.inline.ruler.at("link", partial(_mark_link_syntax, link, "link_open"))
        parser.inline.ruler.at("image", partial(_mark_link_syntax, image, "image"))
    parser.block.ruler.at(
        "html_block",
        _bounded_html_block,
        {"alt": ["paragraph", "reference", "blockquote"]},
    )
    return parser


def _mark_link_syntax(
    rule: Callable[[StateInline, bool], bool],
    token_type: str,
    state: StateInline,
    silent: bool,
) -> bool:
    start, first_token = state.pos, len(state.tokens)
    if not rule(state, silent):
        return False
    if silent:
        return True
    tokens = state.tokens[first_token:]
    token = next(token for token in tokens if token.type == token_type)
    is_image = token_type == "image"
    syntax_end = state.pos
    if "label" not in token.meta:
        label_end = state.md.helpers.parseLinkLabel(
            state, start + is_image, not is_image
        )
        if destination_end := _link_prefix_end(state.src, label_end, state.pos):
            token.meta["destination_span"] = label_end, destination_end
            syntax_end = destination_end

    if state.src.find("\\", start, syntax_end) != -1:
        label_tokens = (token.children or ()) if is_image else tokens
        offset = start + 2 if is_image else 0
        cursor = start
        for child in label_tokens:
            if child.type == "html_inline":
                html_start = offset + child.meta["source_start"]
                if state.src.find("\\", cursor, html_start) != -1:
                    break
                cursor = html_start + len(child.content)
        if state.src.find("\\", cursor, syntax_end) != -1:
            token.meta["escaped_link"] = True
    return True


def _guard_html_open_tag(source: str, start: int, end: int) -> None:
    # CommonMark's repeated attribute matcher otherwise allocates before tokenization.
    if end - start > _MAX_TAG_ATTRIBUTES * 2 and _OVERSIZED_OPEN_TAG.match(
        source, start, end
    ):
        raise SectionBudgetExceeded(_HTML_ATTRIBUTE_LIMIT)


def bounded_html_inline(state: StateInline, silent: bool) -> bool:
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
    def parse_starttag(self, start: int) -> int:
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

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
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
    """Map verified inline destination prefixes, leaving link titles in place."""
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
            content = (
                tuple((child.type, child.content) for child in token.children or ())
                if token.type == "inline"
                else token.content
            )
            block_structure.append((token.type, token.hidden, content))
        if token.type == "html_block":
            html.feed(token.content)
        if token.type != "inline" or token.map is None:
            continue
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
            continue
        first_line, last_line = token.map
        markup = "".join(lines[first_line:last_line])
        if (
            any(
                child.type == "code_inline" and "](" in child.content
                for child in children
            )
            or any(child.meta.get("escaped_link") for child in children)
            or "](#)" in markup
        ):
            raise ValueError("An inline link destination cannot be safely relocated.")
        replacements[first_line] = (
            last_line,
            "".join(
                _replace_verified_links(token.content, links, markup, replace_link)
            ),
        )

    if reference_context is not None:
        _omit_used_definitions(blocks, lines)

    chunks = []
    cursor = 0
    for first_line, (last_line, replacement) in replacements.items():
        chunks.extend(lines[cursor:first_line])
        chunks.append(replacement)
        cursor = last_line
    chunks.extend(lines[cursor:])
    return "".join(chunks)


def _replace_verified_links(
    inline: str,
    links: list[Token],
    markup: str,
    replace_link: Callable[[str, str], str],
) -> Iterator[str]:
    cursor = 0
    for (first, end), target in _verified_link_targets(inline, links, markup):
        yield markup[cursor:first]
        yield replace_link(markup[first:end], target)
        cursor = end
    yield markup[cursor:]


def _link_prefix_end(source: str, start: int, limit: int) -> int | None:
    prefix = _INLINE_LINK_PREFIX.match(source, start, limit)
    if prefix is None:
        return None
    destination = parseLinkDestination(source, prefix.end(), limit)
    if destination.ok and destination.pos < limit:
        delimiter = source[destination.pos]
        if delimiter == ")" or delimiter.isspace():
            return destination.pos
    return None


def _link_prefixes(source: str) -> Iterator[tuple[int, int]]:
    cursor = 0
    for candidate in _INLINE_LINK_PREFIX.finditer(source):
        first = candidate.start()
        if first >= cursor and (end := _link_prefix_end(source, first, len(source))):
            yield first, end
            cursor = end


def _verified_link_targets(
    inline: str, links: list[Token], markup: str
) -> Iterator[tuple[tuple[int, int], str]]:
    # Containers can strip prefixes. Confirm the same ordered spans in the
    # inline tokens and the source without including title or closing syntax.
    for span, token, raw_span in zip_longest(
        _link_prefixes(inline), links, _link_prefixes(markup)
    ):
        if span is None or token is None or raw_span is None:
            raise ValueError("An inline link destination cannot be safely relocated.")
        prefix = markup[slice(*raw_span)]
        if token.meta.get("destination_span") != span or (
            inline[span[0] + 2 : span[1]].lstrip(" \t\r\n")
            != prefix[2:].lstrip(" \t\r\n")
        ):
            raise ValueError("An inline link destination cannot be safely relocated.")
        target = token.attrGet("href" if token.type == "link_open" else "src")
        assert isinstance(target, str)
        yield raw_span, target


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

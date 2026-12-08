"""Record and verify source spans for inline CommonMark link destinations."""

import re
from collections.abc import Callable, Iterator, Sequence
from itertools import zip_longest

from markdown_it.helpers import parseLinkDestination
from markdown_it.rules_inline import StateInline
from markdown_it.token import Token

INLINE_DESTINATION_ERROR = "An inline link destination cannot be safely relocated."
_INLINE_LINK_PREFIX = re.compile(r"\]\([ \t\r\n]*(?=[^\s)])")


def mark_link_syntax(
    rule: Callable[[StateInline, bool], bool],
    token_type: str,
    state: StateInline,
    silent: bool,
) -> bool:
    """Honor the rule's probing mode and mark real inline link tokens."""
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
        if _backslash_outside_html(state.src, start, syntax_end, label_tokens, offset):
            token.meta["escaped_link"] = True
    return True


def _backslash_outside_html(
    source: str, start: int, end: int, label_tokens: Sequence[Token], offset: int
) -> bool:
    cursor = start
    for child in label_tokens:
        if child.type != "html_inline":
            continue
        html_start = offset + child.meta["source_start"]
        if source.find("\\", cursor, html_start) != -1:
            break
        cursor = html_start + len(child.content)
    return source.find("\\", cursor, end) != -1


def replace_verified_links(
    inline: str,
    links: list[Token],
    markup: str,
    replace_link: Callable[[str, str], str],
) -> Iterator[str]:
    """Yield unchanged source and replacements as each destination verifies."""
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
            raise ValueError(INLINE_DESTINATION_ERROR)
        prefix = markup[slice(*raw_span)]
        if token.meta.get("destination_span") != span or (
            inline[span[0] + 2 : span[1]].lstrip(" \t\r\n")
            != prefix[2:].lstrip(" \t\r\n")
        ):
            raise ValueError(INLINE_DESTINATION_ERROR)
        target = token.attrGet("href" if token.type == "link_open" else "src")
        assert isinstance(target, str)
        yield raw_span, target

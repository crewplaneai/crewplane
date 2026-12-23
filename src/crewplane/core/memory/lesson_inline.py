"""Normalize inline lesson prose and preserve code and link boundaries."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, override
from urllib.parse import quote

from .markdown import BoundedHTMLParser
from .markdown_delivery import token_content_with_links
from .markdown_uri import normalize_html_url

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from markdown_it.token import Token

type _TokenPart = tuple[str, str | list[object], Mapping[str, str | int | float]]


class _Anchor(BoundedHTMLParser):
    """Expose ordinary inline HTML anchors as Markdown link attributes."""

    attrs: dict[str, str] | None = None

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "a":
            return
        values = dict(attrs)
        if (
            "href" not in values
            or len(values) != len(attrs)
            or values.keys() - {"href", "title"}
        ):
            return
        self.attrs = {
            "href": quote(
                normalize_html_url(values["href"] or ""),
                safe=":/?#[]@!$&'()*+,;=%",
            )
        }
        if title := values.get("title"):
            self.attrs["title"] = title


def _prose_fragment(token: Token) -> str | None:
    """Keep soft wraps and cosmetic emphasis in the same run of prose."""
    if token.type == "text":
        return token.content
    if token.type == "softbreak":
        return " "
    if token.type in {"em_open", "em_close", "strong_open", "strong_close"}:
        return ""
    if token.type == "html_inline" and re.fullmatch(
        r"</?(?:strong|em|b|i)\s*>", token.content, re.IGNORECASE
    ):
        return ""
    return None


def normalized_prose(text: str) -> str:
    """Collapse each whitespace run to one space, including at the edges."""
    return re.sub(r"\s+", " ", text)


def inline_parts(
    tokens: Sequence[Token], resolve: Callable[[str], str] | None = None
) -> list[object]:
    """Alternate prose strings with (kind, content, attributes) tuples.

    Prose can be empty at either end or between tokens. Soft wraps collapse
    to spaces and hard breaks remain as newlines. Plain HTML code spans
    become inline code in both modes.

    Without a resolver, keep link and image tokens intact. With one, resolve
    Markdown href and src attributes in place before processing image children
    as nested parts. Convert simple HTML anchors to link tuples and resolve
    destinations in other HTML content.
    """
    parts: list[object] = []
    text: list[str] = []
    lines: list[str] = []

    def flush_prose(ends_line: bool) -> None:
        prose = normalized_prose("".join(text))
        text.clear()
        if not parts or lines:
            prose = prose.lstrip(" ")
        lines.append(prose.rstrip(" ") if ends_line else prose)

    for item in _scan_inline(tokens):
        if isinstance(item, str):
            text.append(item)
            continue
        if item is None:
            flush_prose(ends_line=True)
            continue
        flush_prose(ends_line=False)
        parts.append("\n".join(lines))
        lines.clear()
        parts.append(item if isinstance(item, tuple) else _token_part(item, resolve))
    flush_prose(ends_line=True)
    parts.append("\n".join(lines))
    return parts


def _scan_inline(tokens: Sequence[Token]) -> Iterator[str | None | Token | _TokenPart]:
    """Yield prose, hard breaks (None), raw tokens, or complete inline code parts."""
    in_code = False
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        fragment = None if in_code else _prose_fragment(token)
        if fragment is not None:
            yield fragment
            continue
        if token.type == "hardbreak" or (
            not in_code
            and token.type == "html_inline"
            and re.fullmatch(r"<br\s*/?>", token.content, re.IGNORECASE)
        ):
            yield None
            continue
        if token.type == "html_inline" and re.match(
            r"</?code(?:\s|>)", token.content, re.IGNORECASE
        ):
            span = _plain_code_span(token.content, tokens, index)
            if span is not None:
                code, index = span
                yield code
                continue
            in_code = not token.content.startswith("</")
        yield token


def _plain_code_span(
    tag: str, tokens: Sequence[Token], index: int
) -> tuple[_TokenPart, int] | None:
    """Return the code part and the index after its closing tag for a plain span."""
    closing = index + 1
    if (
        re.fullmatch(r"<code\s*>", tag, re.IGNORECASE)
        and closing < len(tokens)
        and tokens[index].type == "text"
        and tokens[closing].type == "html_inline"
        and re.fullmatch(r"</code\s*>", tokens[closing].content, re.IGNORECASE)
    ):
        return ("code_inline", tokens[index].content, {}), closing + 1
    return None


def _token_part(token: Token, resolve: Callable[[str], str] | None) -> _TokenPart:
    if resolve is None:
        return token.type, token.content, token.attrs

    if token.type == "html_inline":
        if re.fullmatch(r"</a\s*>", token.content, re.IGNORECASE):
            return "link_close", "", {}
        anchor = _Anchor()
        anchor.feed(token.content)
        anchor.close()
        if anchor.attrs is not None:
            attrs = anchor.attrs
            attrs["href"] = resolve(attrs["href"])
            return "link_open", "", attrs

    if token.type in {"link_open", "image"}:
        key = "href" if token.type == "link_open" else "src"
        token.attrSet(key, resolve(str(token.attrs[key])))
    content = (
        inline_parts(token.children or (), resolve)
        if token.type == "image"
        else token_content_with_links(token, resolve)
    )
    return token.type, content, token.attrs

"""Normalize inline lesson prose and preserve code and link boundaries."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING
from urllib.parse import quote

from .markdown import BoundedHTMLParser
from .markdown_delivery import token_content_with_links
from .markdown_uri import normalize_html_url

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from markdown_it.token import Token


class _Anchor(BoundedHTMLParser):
    """Expose ordinary inline HTML anchors as Markdown link attributes."""

    attrs: dict[str, str] | None = None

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
    return re.sub(r"\s+", " ", text)


def inline_parts(
    tokens: Sequence[Token], resolve: Callable[[str], str] | None = None
) -> list[object]:
    parts: list[object] = []
    text: list[str] = []
    lines: list[str] = []

    def flush_prose(ends_line: bool) -> None:
        prose = normalized_prose("".join(text))
        text.clear()
        if not parts or lines:
            prose = prose.lstrip(" ")
        lines.append(prose.rstrip(" ") if ends_line else prose)

    in_code = False
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        fragment = None if in_code else _prose_fragment(token)
        if fragment is not None:
            text.append(fragment)
            continue
        if token.type == "hardbreak" or (
            not in_code
            and token.type == "html_inline"
            and re.fullmatch(r"<br\s*/?>", token.content, re.IGNORECASE)
        ):
            flush_prose(ends_line=True)
            continue
        flush_prose(ends_line=False)
        parts.append("\n".join(lines))
        lines.clear()
        if token.type == "html_inline" and re.match(
            r"</?code(?:\s|>)", token.content, re.IGNORECASE
        ):
            if (
                re.fullmatch(r"<code\s*>", token.content, re.IGNORECASE)
                and index + 1 < len(tokens)
                and tokens[index].type == "text"
                and tokens[index + 1].type == "html_inline"
                and re.fullmatch(
                    r"</code\s*>", tokens[index + 1].content, re.IGNORECASE
                )
            ):
                parts.append(("code_inline", tokens[index].content, {}))
                index += 2
                continue
            in_code = not token.content.startswith("</")
        if resolve is None:
            # Rendering needs the prose boundaries without resolving or changing links.
            parts.append((token.type, token.content, token.attrs))
            continue
        if token.type == "html_inline":
            if re.fullmatch(r"</a\s*>", token.content, re.IGNORECASE):
                parts.append(("link_close", "", {}))
                continue
            anchor = _Anchor()
            anchor.feed(token.content)
            anchor.close()
            if anchor.attrs is not None:
                attrs = anchor.attrs
                attrs["href"] = resolve(attrs["href"])
                parts.append(("link_open", "", attrs))
                continue
        if token.type in {"link_open", "image"}:
            key = "href" if token.type == "link_open" else "src"
            token.attrSet(key, resolve(str(token.attrs[key])))
        content = (
            inline_parts(token.children or (), resolve)
            if token.type == "image"
            else token_content_with_links(token, resolve)
        )
        parts.append((token.type, content, token.attrs))
    flush_prose(ends_line=True)
    parts.append("\n".join(lines))
    return parts

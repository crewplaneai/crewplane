"""Freeze source-relative links before Markdown sections share a prompt."""

import re
from bisect import bisect_right
from collections.abc import Callable, Iterator, Sequence
from functools import partial
from io import StringIO
from itertools import accumulate
from typing import cast

from markdown_it import MarkdownIt
from markdown_it.common.utils import escapeHtml, unescapeAll
from markdown_it.renderer import RendererHTML
from markdown_it.rules_inline import image, link
from markdown_it.rules_inline.state_inline import StateInline
from markdown_it.token import Token
from markdown_it.utils import EnvType, OptionsDict

from .markdown import (
    MAX_EXPANDED_SECTION_BYTES,
    ReferenceDefinition,
    SectionBudgetExceeded,
    bounded_html_inline,
    bounded_markdown_parser,
    check_expansion,
    markdown_lines,
    reference_target,
    reference_target_size,
)
from .markdown_css import css_url_spans, deliverable_css_urls
from .markdown_evidence import (
    EvidenceEdit,
    EvidenceTarget,
    HTMLTarget,
    ResponsiveTargets,
    StyleTargets,
    html_evidence_edits,
    resolve_responsive_url,
    responsive_urls,
)
from .markdown_uri import normalize_html_url, relative_uri_path, resolve_uri_path

_CSS_QUOTED_ESCAPE = re.compile(r'["\\\n\r\f]')


def _record_inline_html(
    source: str,
    html_edits: Callable[[str], list[EvidenceEdit]],
    edits: list[EvidenceEdit],
    state: StateInline,
    silent: bool,
) -> bool:
    start = state.pos
    if not bounded_html_inline(state, silent):
        return False
    if not silent and state.src is source:
        edits.extend(
            (start + first, start + last, target)
            for first, last, target in html_edits(state.tokens[-1].content)
        )
    return True


def _record_inline_link(
    rule: Callable[[StateInline, bool], bool],
    token_type: str,
    resolve: Callable[[str], str],
    source: str,
    edits: list[EvidenceEdit],
    state: StateInline,
    silent: bool,
) -> bool:
    start, count = state.pos, len(state.tokens)
    if not rule(state, silent):
        return False
    if not silent and state.src is source:
        token = next(t for t in state.tokens[count:] if t.type == token_type)
        is_link = token_type == "link_open"
        href = str(token.attrGet("href" if is_link else "src") or "")
        if "label" in token.meta or href != resolve(href):
            first_label = start if is_link else start + 1
            close = state.md.helpers.parseLinkLabel(state, first_label, is_link)
            edits.append(
                (close + 1, state.pos, (href, str(token.attrGet("title") or "")))
            )
    return True


def _reference_source_edits(
    source: str,
    first_line: int,
    original: list[str],
    offsets: list[int],
    edits: list[EvidenceEdit],
) -> Iterator[EvidenceEdit]:
    lines = source.split("\n")
    starts = list(accumulate((len(line) + 1 for line in lines), initial=0))
    shifts = []
    for index, line in enumerate(lines, first_line):
        raw = original[index].rstrip()
        content = line.strip()
        start = raw.rfind(content)
        suffix = raw[start + len(content) :]
        if start < 0 or (suffix and not re.fullmatch(r"\s+#+", suffix)):
            raise ValueError("CommonMark inline source could not be mapped.")
        shifts.append(offsets[index] + start - (len(line) - len(line.lstrip())))

    def locate(pos: int) -> int:
        rel = bisect_right(starts, pos) - 1
        return shifts[rel] + pos - starts[rel]

    for start, end, replacement in edits:
        if not isinstance(replacement, tuple) and source.find("\n", start, end) != -1:
            raise ValueError("A multiline HTML attribute may share container markup.")
        yield locate(start), locate(end), replacement


def inline_evidence_links(
    path: str,
    text: str,
    references: dict[str, ReferenceDefinition],
    remaining: int,
    destination: str = "",
) -> tuple[int, str]:
    """Render links relative to the destination, or to the memory root for recall."""
    normalized = _normalize_markdown(text)
    resolve = partial(evidence_destination, path, relative_to=destination)
    try:
        edits = _document_evidence_edits(normalized, references, resolve)
    except SectionBudgetExceeded:
        raise
    except (IndexError, ValueError):
        return _render_reference_html(normalized, references, remaining, resolve)
    if not edits:
        return 0, text
    return _apply_evidence_edits(normalized, edits, resolve, remaining)


def token_content_with_links(token: Token, resolve: Callable[[str], str]) -> str:
    """Resolve HTML and CSS destinations without remapping token source lines."""
    if token.type not in {"html_inline", "html_block"}:
        return token.content
    result = _Delivery(MAX_EXPANDED_SECTION_BYTES, resolve)
    result.apply_edits(
        token.content, html_evidence_edits(token.content, resolve, verify_styles=True)
    )
    return result.finish()[1]


def normalize_html_evidence(text: str, resolve: Callable[[str], str]) -> str:
    normalized = _normalize_markdown(text)
    edits = _document_evidence_edits(normalized, {}, resolve, html_only=True)
    if not edits:
        return text
    _, normalized = _apply_evidence_edits(
        normalized, edits, resolve, MAX_EXPANDED_SECTION_BYTES
    )
    return normalized


def _normalize_markdown(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\0", "\ufffd")


def _apply_evidence_edits(
    text: str,
    edits: list[tuple[int, int, EvidenceTarget | None]],
    resolve: Callable[[str], str],
    remaining: int,
) -> tuple[int, str]:
    result = _Delivery(remaining, resolve)
    result.apply_edits(text, sorted(edits, key=lambda edit: edit[0]))
    return result.finish()


def _document_evidence_edits(
    text: str,
    references: dict[str, ReferenceDefinition],
    resolve: Callable[[str], str],
    html_only: bool = False,
) -> list[tuple[int, int, EvidenceTarget | None]]:
    parser = bounded_markdown_parser({"store_labels": True, "inline_definitions": True})
    env: dict[str, object] = {"references": references.copy()}
    blocks = parser.block.parse(text, parser, env, []) or []
    lines = markdown_lines(text)
    offsets = list(accumulate(map(len, lines), initial=0))
    document_edits: list[tuple[int, int, EvidenceTarget | None]] = []
    html_edits = partial(html_evidence_edits, resolve=resolve, verify_styles=html_only)
    for token in blocks:
        if token.map is None:
            continue
        first, last = token.map
        if token.type == "definition" and not html_only:
            # A definition on its own continuation lines can be removed after
            # inlining. A list or quote marker on those lines must survive.
            bullet_continuation = (
                token.level == 2
                and lines[first].lstrip(" \t").startswith("[")
                and all(
                    line.startswith(("  ", "\t", " \t")) for line in lines[first:last]
                )
            )
            if token.level and not bullet_continuation:
                raise ValueError("A nested definition shares its container markup.")
            document_edits.append((offsets[first], offsets[last], None))
        elif token.type in {"inline", "html_block"}:
            source = token.content.rstrip("\n")
            edits = (
                _inline_evidence_edits(
                    parser, env, source, resolve, html_edits, html_only
                )
                if token.type == "inline"
                else html_edits(source)
            )
            if edits:
                document_edits.extend(
                    _reference_source_edits(source, first, lines, offsets, edits)
                )
    return document_edits


def _inline_evidence_edits(
    parser: MarkdownIt,
    env: dict[str, object],
    source: str,
    resolve: Callable[[str], str],
    html_edits: Callable[[str], list[EvidenceEdit]],
    html_only: bool,
) -> list[EvidenceEdit]:
    edits: list[EvidenceEdit] = []
    if not html_only:
        parser.inline.ruler.at(
            "link",
            partial(_record_inline_link, link, "link_open", resolve, source, edits),
        )
        parser.inline.ruler.at(
            "image",
            partial(_record_inline_link, image, "image", resolve, source, edits),
        )
    parser.inline.ruler.at(
        "html_inline", partial(_record_inline_html, source, html_edits, edits)
    )
    parser.inline.parse(source, parser, env, [])
    return edits


class _Delivery:
    def __init__(self, remaining: int, resolve: Callable[[str], str]) -> None:
        self.remaining = remaining
        self.resolve = resolve
        self.size = 0
        self.parts: list[str] = []
        self.trailing_lines = 0
        self.replacements: dict[EvidenceTarget, tuple[str, int]] = {}

    def apply_edits(
        self, text: str, edits: Sequence[tuple[int, int, EvidenceTarget | None]]
    ) -> None:
        cursor = 0
        for start, end, target in edits:
            self.append(text[cursor:start])
            if target is None:
                self.append("\n" * text.count("\n", start, end))
            else:
                markup, size = self._replacement(target)
                self.append(markup, size)
            cursor = end
        self.append(text[cursor:])

    def _replacement(self, target: EvidenceTarget) -> tuple[str, int]:
        if target not in self.replacements:
            self.replacements[target] = self._render_target(target)
        return self.replacements[target]

    def _render_target(self, target: EvidenceTarget) -> tuple[str, int]:
        if isinstance(target, ResponsiveTargets):
            rendered = (
                (start, end, resolve_responsive_url(self.resolve, url))
                for start, end, url in responsive_urls(target.value)
            )
            return self._render_html_targets(target.value, rendered)
        if isinstance(target, StyleTargets):
            return self._render_html_targets(
                target.value, self._css_replacements(target)
            )
        if isinstance(target, HTMLTarget):
            href = self.resolve(target.value)
            prefix = "=" if target.valueless else ""
            size = _escaped_html_size(href) + 2 + len(prefix)
            self.ensure(size)
            return f'{prefix}"{escapeHtml(href)}"', size
        href, title = target
        href = self.resolve(href)
        size = reference_target_size(href, title) + 2
        self.ensure(size)
        return f"({reference_target(href, title)})", size

    def _css_replacements(self, target: StyleTargets) -> Iterator[tuple[int, int, str]]:
        urls = (
            css_url_spans(target.value)
            if target.verify
            else deliverable_css_urls(target.value)
        )
        for start, end, url in urls:
            resolved = self.resolve(normalize_html_url(url))
            if resolved != url:
                quoted = _CSS_QUOTED_ESCAPE.sub(
                    lambda match: f"\\{ord(match[0]):x} ", resolved
                )
                yield start, end, f'"{quoted}"'

    def _render_html_targets(
        self, value: str, targets: Iterator[tuple[int, int, str]]
    ) -> tuple[str, int]:
        output = StringIO()
        output.write('"')
        size, cursor = 2, 0

        def append(part: str) -> None:
            nonlocal size
            size += _escaped_html_size(part)
            self.ensure(size)
            output.write(escapeHtml(part))

        for start, end, replacement in targets:
            append(value[cursor:start])
            append(replacement)
            cursor = end
        append(value[cursor:])
        output.write('"')
        return output.getvalue(), size

    def ensure(self, size: int) -> None:
        check_expansion(size + self.trailing_lines, self.remaining - self.size)

    def append(self, text: str, size: int | None = None) -> None:
        body = text.rstrip("\n")
        trailing_lines = len(text) - len(body)
        if body:
            size = len(body.encode()) if size is None else size
            self.ensure(size)
            if self.trailing_lines:
                self.parts.append("\n" * self.trailing_lines)
                self.size += self.trailing_lines
                self.trailing_lines = 0
            self.parts.append(body)
            self.size += size
        self.trailing_lines += trailing_lines

    def finish(self) -> tuple[int, str]:
        return self.size, "".join(self.parts)


def _escaped_html_size(value: str) -> int:
    return (
        (len(value) if value.isascii() else len(value.encode()))
        + 4 * value.count("&")
        + 3 * (value.count("<") + value.count(">"))
        + 5 * value.count('"')
    )


def _render_reference_html(
    text: str,
    references: dict[str, ReferenceDefinition],
    remaining: int,
    destination: Callable[[str], str],
) -> tuple[int, str]:
    """Preserve container structure when definition lines cannot be removed directly."""
    parser = bounded_markdown_parser({"store_labels": True})
    env: EnvType = {"references": references.copy()}
    blocks = parser.parse(text, env)
    renderer = cast(RendererHTML, parser.renderer)
    result = _Delivery(remaining, destination)

    def render_tokens(tokens: Sequence[Token], options: OptionsDict) -> None:
        for index, token in enumerate(tokens):
            if token.type == "inline":
                render_tokens(token.children or (), options)
                continue
            if token.type in {"html_inline", "html_block"}:
                result.apply_edits(
                    token.content, html_evidence_edits(token.content, destination)
                )
                continue
            if token.type in {"link_open", "image"}:
                attribute = "href" if token.type == "link_open" else "src"
                token.attrSet(
                    attribute, destination(str(token.attrGet(attribute) or ""))
                )
            if token.type == "image":
                token.attrSet(
                    "alt", renderer.renderInlineAsText(token.children, options, env)
                )
            size = sum(
                _escaped_html_size(key) + _escaped_html_size(str(value))
                for key, value in token.attrItems()
            )
            if token.type in {"text", "code_inline", "code_block", "fence"}:
                size += _escaped_html_size(token.content)
            if token.type == "fence" and (
                info := unescapeAll(token.info).split(None, 1)
            ):
                size += _escaped_html_size(options.langPrefix + info[0])
            result.ensure(size)
            rule = renderer.rules.get(token.type, renderer.renderToken)
            if token.type == "image":
                rule = renderer.renderToken
            result.append(rule(tokens, index, options, env))

    render_tokens(blocks, parser.options)
    return result.finish()


def evidence_destination(source: str, destination: str, relative_to: str = "") -> str:
    if destination.startswith("/") or re.match(
        r"^[A-Za-z][A-Za-z0-9+.-]*:", destination
    ):
        return destination
    path_and_query, hash_mark, fragment = destination.partition("#")
    path, query_mark, query = path_and_query.partition("?")
    resolved = resolve_uri_path(source, path)
    if relative_to or not source.startswith("/"):
        resolved = relative_uri_path(resolved, relative_to)
    return resolved + query_mark + query + hash_mark + fragment

"""Compare complete Markdown using source-relative evidence bindings."""

import re

from markdown_it.token import Token

from .markdown import (
    ReferenceDefinition,
    map_markdown_links,
    markdown_lines,
    parse_markdown,
)
from .markdown_delivery import normalize_html_evidence
from .markdown_evidence import HTML_EVIDENCE_ATTRIBUTES, has_html_evidence
from .markdown_uri import markdown_link_destination
from .models import digest_payload


def markdown_meaning(source: str, text: str) -> str:
    """Verify relocation preserves the Markdown and its source-relative targets."""
    targets: list[str] = []

    def resolve_link(prefix: str, target: str) -> str:
        destination = markdown_link_destination(source, target)
        if isinstance(destination, str):
            return prefix
        targets.append(digest_payload(destination))
        return "]("

    def resolve_html(target: str) -> str:
        return digest_payload(markdown_link_destination(source, target))

    try:
        normalized = (
            normalize_html_evidence(text, resolve_html)
            if has_html_evidence(text)
            else text
        )
        mapped = map_markdown_links(
            normalized,
            resolve_link,
            reject_unresolved_references=True,
            mapped_html=HTML_EVIDENCE_ATTRIBUTES,
        )
    except (IndexError, ValueError):
        return digest_payload((source, text))
    return digest_payload((mapped, targets))


_OUTER_ITEM_MARKER = re.compile(r" {0,3}(?:[-+*]|[0-9]{1,9}[.)])([ \t]+|(?=[\r\n]|\Z))")


def comparable_list_item(
    markdown: str, reference_context: dict[str, ReferenceDefinition] | None = None
) -> str:
    """Normalize the outer marker and prose wrapping for comparison only."""
    lines = markdown_lines(markdown)
    if not lines or (marker := _OUTER_ITEM_MARKER.match(lines[0])) is None:
        return markdown
    prefix = marker[0].expandtabs(4)
    padding = len(prefix) - marker.start(1)
    rest = lines[0][marker.end() :]
    # An empty marker line has one implicit column of padding, even with tabs.
    if not rest.rstrip("\r\n"):
        padding = 1
    indent = marker.start(1) + (padding if padding <= 4 else 1)
    lines[0] = "- " + prefix[indent:] + rest
    lines[1:] = [_comparable_continuation(line, indent) for line in lines[1:]]
    candidate = "".join(lines)
    try:
        # Changing the container width can turn code or lazy prose into active
        # Markdown. Compare the blocks before parsing any inline content.
        if candidate != markdown:
            original = _parsed_item_body(markdown, reference_context)
            if original is None or original != _parsed_item_body(
                candidate, reference_context
            ):
                return markdown
        if len(lines) == 1:
            return candidate
        env: dict[str, object] = {"references": dict(reference_context or {})}
        return _fold_soft_breaks(lines, parse_markdown(candidate, env))
    except ValueError:
        return markdown


def _parsed_item_body(
    markdown: str, reference_context: dict[str, ReferenceDefinition] | None
) -> list[Token] | None:
    env: dict[str, object] = {"references": dict(reference_context or {})}
    blocks = parse_markdown(markdown, env, inline_definitions=True, blocks_only=True)
    if not blocks or blocks[0].type not in {"ordered_list_open", "bullet_list_open"}:
        return None
    end = next(
        index
        for index, token in enumerate(blocks)
        if token.level == 0 and token.nesting == -1
    )
    body, definitions = blocks[2 : end - 1], blocks[end + 1 :]
    if any(token.level == 1 for token in body) or any(
        token.type != "definition" for token in definitions
    ):
        return None
    # Equal block tokens include the literal inline text and reference definitions.
    return body + definitions


def _fold_soft_breaks(lines: list[str], body: list[Token]) -> str:
    for token in body:
        # Only direct prose in the outer item has no nested container prefixes.
        if token.type != "inline" or token.level != 3 or token.map is None:
            continue
        start, end = token.map
        breaks = [
            child.type
            for child in token.children or ()
            if child.type in {"softbreak", "hardbreak"}
        ]
        # Multiline code spans and HTML can hide newlines from the break tokens.
        if len(breaks) != end - start - 1:
            continue
        for index, kind in enumerate(breaks, start):
            if kind == "softbreak":
                lines[index] = lines[index].rstrip(" \t\r\n") + " "
                lines[index + 1] = lines[index + 1].lstrip(" \t")
    return "".join(lines)


def _comparable_continuation(line: str, indent: int) -> str:
    offset = column = 0
    while offset < len(line) and line[offset] in " \t" and column < indent:
        column += 4 - column % 4 if line[offset] == "\t" else 1
        offset += 1
    if column < indent:
        return line
    if column == indent and line[offset:] in {"", "\n"}:
        return line[offset:]
    return "  " + " " * (column - indent) + line[offset:]

"""Validate completeness inside one bullet without importing outside advice."""

import re

from markdown_it.token import Token

from .check_requests import FORWARD_REFERENCE
from .heading_tokens import procedure_tree, visible_heading
from .markdown import markdown_lines, parse_markdown


def has_forward_reference(token: Token) -> bool:
    """Check visible prose because markup can hide word boundaries."""
    return token.type == "inline" and bool(
        FORWARD_REFERENCE.search(visible_heading(token))
    )


def bullet_checks_complete(markdown: str) -> bool:
    """Reject unresolved forward prerequisites and unclosed fences.

    Validation only examines the already-delimited item. It cannot recover
    missing steps from neighboring items, file titles or filing topics.
    """
    authored = markdown_lines(markdown)
    if not authored:
        return False
    first_line = authored[0].expandtabs(4)
    marker = re.match(r" {0,3}(?:[-+*]|[0-9]{1,9}[.)])( *)(.*)", first_line)
    if marker is None:
        return False
    # Strip the outer item only, preserving the check structure inside it.
    padding = len(marker[1]) if 1 <= len(marker[1]) <= 4 else 1
    indent = marker.start(1) + padding
    continuation = []
    for line in authored[1:]:
        expanded = line.expandtabs(4)
        leading = len(expanded) - len(expanded.lstrip(" "))
        continuation.append(expanded[min(indent, leading) :])
    body = first_line[indent:] + "".join(continuation)
    if not body.endswith(("\r", "\n")):
        body += "\n"
    lines = markdown_lines(body)
    blocks = parse_markdown(body)
    for token in blocks:
        if token.type != "fence" or token.map is None:
            continue
        first, last = token.map
        # The parser strips container prefixes and omits both fence markers from
        # content. An unclosed fence has only the opening line outside its content.
        if last - first != token.content.count("\n") + 2:
            return False
    _, _, required = procedure_tree(blocks, lines, [], None)
    return all(end is not None and end <= len(lines) for _, end in required)

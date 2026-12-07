"""Validate Markdown anchors and preserve link targets during topic moves."""

import os
import re
from collections import Counter
from collections.abc import Callable
from functools import cache
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote, urlsplit

from markdown_it.common.utils import unescapeAll
from markdown_it.token import Token

from crewplane.architecture.safe_file_operations import safe_file_operations
from crewplane.architecture.safe_file_paths import is_safe_path_component
from crewplane.core.memory.generated_evidence import refresh_rebased_evidence
from crewplane.core.memory.markdown import (
    check_css_relocation,
    map_markdown_links,
    parse_markdown,
)
from crewplane.core.memory.markdown_uri import (
    decode_unreserved,
    relative_uri_path,
    resolve_markdown_uri_path,
)
from crewplane.core.memory.project import MEMORY_ROOT, canonical_markdown
from crewplane.core.memory.sections import MarkdownSection

from .snapshot import SourceFile, directory_identity

type FindMovedTarget = Callable[[str, str], str | None]


def moved_target_lookup(
    project: Path, source: SourceFile, moves: dict[tuple[str, str], str]
) -> FindMovedTarget:
    source_uri = quote(source.path, safe="/")

    def identity(path: str) -> tuple[int, int]:
        with safe_file_operations().open_contained_file(
            project, f"{MEMORY_ROOT}/{path}"
        ) as descriptor:
            return directory_identity(os.fstat(descriptor))

    @cache
    def is_source_alias(path: str) -> bool:
        segments = tuple(unquote(part, errors="strict") for part in path.split("/"))
        if not all(is_safe_path_component(part) for part in segments):
            return False
        candidate = "/".join(segments)
        if not canonical_markdown(candidate):
            return False
        try:
            actual = identity(candidate)
        except FileNotFoundError:
            return False
        if identity(source.path) != source.identity:
            raise ValueError("The captured Markdown link target changed.")
        return actual == source.identity

    def find(path: str, anchor: str) -> str | None:
        path = decode_unreserved(path)
        if target := moves.get((path, anchor)):
            return target
        if (target := moves.get((source_uri, anchor))) and is_source_alias(path):
            return target
        return None

    return find


def heading_slug(title: str) -> str:
    return re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-")


def _heading_slugs(text: str) -> tuple[str, ...]:
    tokens = parse_markdown(text)
    return tuple(
        heading_slug(_heading_text(title.children or []))
        for heading, title in zip(tokens, tokens[1:], strict=False)
        if heading.type == "heading_open" and title.type == "inline"
    )


def _heading_anchors(slugs: tuple[str, ...]) -> tuple[str, ...]:
    assigned: set[str] = set()
    anchors: list[str] = []
    suffixes: Counter[str] = Counter()
    for slug in slugs:
        candidate = slug
        while candidate in assigned:
            suffixes[slug] += 1
            candidate = f"{slug}-{suffixes[slug]}"
        assigned.add(candidate)
        anchors.append(candidate)
    return tuple(anchors)


def _heading_text(tokens: list[Token]) -> str:
    parts = []
    for token in tokens:
        if token.type in {"text", "code_inline"}:
            parts.append(token.content)
        elif token.type in {"softbreak", "hardbreak"}:
            parts.append(" ")
        elif token.type == "image":
            parts.append(_heading_text(token.children or []))
        elif token.nesting == 0:
            raise ValueError("A heading anchor cannot be verified.")
    return "".join(parts)


def _resolved_target(source: str, target: str) -> tuple[str, str]:
    parsed = urlsplit(target)
    if target.startswith("/") or parsed.scheme:
        return target, ""
    return resolve_markdown_uri_path(source, parsed.path), target[len(parsed.path) :]


def rewrite_links(
    text: str, source: str, destination: str, find_moved: FindMovedTarget
) -> str:
    expected: list[tuple[str, str]] = []

    def moved_target(target: str, path: str) -> str | None:
        parsed = urlsplit(target)
        if target.startswith("/") or parsed.scheme:
            return None
        return find_moved(path, unquote(parsed.fragment, errors="strict"))

    def reference_unchanged(target: str) -> bool:
        path, _ = _resolved_target(source, target)
        return source == destination and moved_target(target, path) is None

    def check_css(target: str) -> None:
        if source != destination:
            check_css_relocation(target)
        path, _ = _resolved_target(source, target)
        if moved_target(target, path) is not None:
            raise ValueError("An incoming CSS destination cannot be safely relocated.")

    def link(prefix: str, target: str) -> str:
        path, suffix = _resolved_target(source, target)
        parsed = urlsplit(target)
        if not target.startswith("/") and not parsed.scheme:
            moved = moved_target(target, path)
            if moved or source != destination:
                path = quote(moved, safe="/") if moved else path
                expected.append((path, suffix))
                relative = relative_uri_path(path, destination) + suffix
                if "(" in relative or ")" in relative:
                    raise ValueError(
                        "The destination cannot be written as a simple link."
                    )
                if unescapeAll(relative) != relative:
                    relative = relative.replace("&", "&amp;")
                return "](" + relative
        expected.append((path, suffix))
        return prefix

    rewritten = map_markdown_links(
        text,
        link,
        reference_unchanged=reference_unchanged,
        check_css=check_css,
    )
    if rewritten == text:
        return text
    actual: list[tuple[str, str]] = []

    def inspect(prefix: str, target: str) -> str:
        actual.append(_resolved_target(destination, target))
        return prefix

    map_markdown_links(rewritten, inspect, reference_unchanged=reference_unchanged)
    if actual != expected:
        raise ValueError(
            "Rewritten links no longer resolve to the intended destinations."
        )
    return refresh_rebased_evidence(text, rewritten)


class _AnchorParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.anchors: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del tag
        self.anchors.update(
            value for name, value in attrs if value and name in {"id", "name"}
        )


def _explicit_anchors(text: str) -> set[str]:
    if "<" not in text:
        return set()
    parser = _AnchorParser()
    for token in parse_markdown(text):
        if token.type == "html_block":
            parser.feed(token.content)
        for child in token.children or ():
            if child.type == "html_inline":
                parser.feed(child.content)
    return parser.anchors


def moved_link_targets(
    original: str,
    destination: str,
    source_path: str,
    destination_path: str,
    sections: tuple[MarkdownSection, ...],
) -> dict[tuple[str, str], str]:
    moved_anchors: Counter[str] = Counter()
    for section in sections:
        if _explicit_anchors(section.markdown):
            raise ValueError("An explicit HTML anchor cannot be safely relocated.")
        moved_anchors.update(_heading_slugs(section.markdown))
    if not moved_anchors or any(
        not anchor or count != 1 for anchor, count in moved_anchors.items()
    ):
        raise ValueError("Ambiguous destination headings.")
    source_slugs = _heading_slugs(original)
    source_counts = Counter(source_slugs)
    destination_slugs = _heading_slugs(destination)
    destination_anchors = set(_heading_anchors(destination_slugs)) | _explicit_anchors(
        destination
    )
    source_ids = _heading_anchors(source_slugs)
    changed_ids = {
        slug
        for slug, fragment in zip(source_slugs, source_ids, strict=True)
        if slug != fragment
    }
    remaining_slugs = tuple(slug for slug in source_slugs if slug not in moved_anchors)
    remaining_ids = tuple(
        fragment
        for slug, fragment in zip(source_slugs, source_ids, strict=True)
        if slug not in moved_anchors
    )
    if (
        any(source_counts[anchor] != 1 for anchor in moved_anchors)
        or moved_anchors.keys()
        & (destination_anchors | changed_ids | _explicit_anchors(original))
        or remaining_ids != _heading_anchors(remaining_slugs)
    ):
        raise ValueError("A repeated heading would change a lesson anchor.")
    source_uri = quote(source_path, safe="/")
    return {(source_uri, anchor): destination_path for anchor in moved_anchors}


def verify_destination_anchors(
    proposed: str, moves: dict[tuple[str, str], str]
) -> None:
    proposed_slugs = _heading_slugs(proposed)
    proposed_counts = Counter(proposed_slugs)
    proposed_ids = dict(
        zip(proposed_slugs, _heading_anchors(proposed_slugs), strict=True)
    )
    if any(
        proposed_counts[anchor] != 1 or proposed_ids[anchor] != anchor
        for _, anchor in moves
    ):
        raise ValueError("The destination would change a lesson anchor.")


def navigation_link(path: str) -> str:
    label = re.sub(r"([\\\[\]*_`<>!&])", r"\\\1", PurePosixPath(path).stem)
    return f"- [{label}]({quote(path, safe='/')})"

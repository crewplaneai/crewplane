"""Validate Markdown anchors and preserve link targets during topic moves."""

import re
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from functools import cache
from itertools import chain
from typing import override
from urllib.parse import SplitResult, quote, urlsplit

from markdown_it.common.utils import unescapeAll
from markdown_it.token import Token

from crewplane.core.memory.generated_evidence import refresh_rebased_evidence
from crewplane.core.memory.markdown import (
    BoundedHTMLParser,
    check_css_relocation,
    map_markdown_links,
    parse_html_tokens,
    parse_markdown,
)
from crewplane.core.memory.markdown_uri import (
    decode_memory_fragment,
    decode_unreserved,
    normalize_html_url,
    relative_uri_path,
    resolve_markdown_uri_path,
    resolve_uri_path,
)
from crewplane.core.memory.sections import MarkdownSection

from .snapshot import SourceFile, SourceSnapshot, link_identity

type FindMovedTarget = Callable[[str, str], str | None]
type _HeadingBindings = dict[str, tuple[str, int]]


def moved_target_lookup(
    snapshot: SourceSnapshot, source: SourceFile, moves: dict[tuple[str, str], str]
) -> FindMovedTarget:
    """Return a lookup from source URI and anchor to the moved path or None.

    Exact matches take precedence. An uncached comparison of distinct filesystem
    paths raises ValueError if the source identity differs from the snapshot.
    """
    source_uri = quote(source.path, safe="/")

    @cache
    def is_source_alias(path: str) -> bool:
        candidate = snapshot.link_path(path)
        if candidate is None:
            return False
        if candidate == source.path:
            return True
        try:
            actual = link_identity(snapshot.project_root, candidate)
        except FileNotFoundError:
            return False
        if link_identity(snapshot.project_root, source.path) != source.identity:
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
    """Return the lowercase heading slug before duplicate suffixes are assigned."""
    return re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-")


def _headings(text: str) -> list[tuple[int, str]]:
    tokens = parse_markdown(text)
    return [
        (heading.map[0] + 1, heading_slug(_heading_text(title.children or [])))
        for heading, title in zip(tokens, tokens[1:], strict=False)
        if heading.type == "heading_open" and heading.map and title.type == "inline"
    ]


def _heading_slugs(text: str) -> tuple[str, ...]:
    return tuple(slug for _, slug in _headings(text))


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


def _relative_uri(target: str) -> SplitResult | None:
    parsed = urlsplit(target)
    return None if target.startswith("/") or parsed.scheme else parsed


@dataclass(frozen=True, slots=True)
class _ResolvedTarget:
    path: str
    suffix: str
    relative_fragment: str | None

    def moved_path(self, find_moved: FindMovedTarget) -> str | None:
        """Look up relative links, including those with an empty fragment."""
        if self.relative_fragment is None:
            return None
        return find_moved(self.path, decode_memory_fragment(self.relative_fragment))


def _resolved_target(source: str, target: str) -> _ResolvedTarget:
    parsed = _relative_uri(target)
    if parsed is None:
        return _ResolvedTarget(target, "", None)
    path = resolve_markdown_uri_path(source, parsed.path)
    return _ResolvedTarget(path, target[len(parsed.path) :], parsed.fragment)


def _relative_link_prefix(path: str, destination: str, suffix: str) -> str:
    relative = relative_uri_path(path, destination) + suffix
    if "(" in relative or ")" in relative:
        raise ValueError("The destination cannot be written as a simple link.")
    if unescapeAll(relative) != relative:
        relative = relative.replace("&", "&amp;")
    return "](" + relative


def rewrite_links(
    text: str, source: str, destination: str, find_moved: FindMovedTarget
) -> str:
    """Return Markdown rebased to the destination and any moved headings.

    Preserve query strings, fragments and titles. Raise ValueError for unsafe
    relocations or if rewriting changes the ordered list of intended targets.
    """
    expected: list[tuple[str, str]] = []

    def reference_unchanged(target: str) -> bool:
        resolved = _resolved_target(source, target)
        return source == destination and resolved.moved_path(find_moved) is None

    def check_css(target: str) -> None:
        if source != destination:
            check_css_relocation(target)
        if _resolved_target(source, target).moved_path(find_moved) is not None:
            raise ValueError("An incoming CSS destination cannot be safely relocated.")

    def link(prefix: str, target: str) -> str:
        resolved = _resolved_target(source, target)
        moved = resolved.moved_path(find_moved)
        path = quote(moved, safe="/") if moved else resolved.path
        expected.append((path, resolved.suffix))
        if resolved.relative_fragment is None or (not moved and source == destination):
            return prefix
        return _relative_link_prefix(path, destination, resolved.suffix)

    rewritten = map_markdown_links(
        text, link, reference_unchanged=reference_unchanged, check_css=check_css
    )
    if rewritten == text:
        return text
    _verify_rewritten_links(rewritten, destination, expected, reference_unchanged)
    return refresh_rebased_evidence(text, rewritten)


def _verify_rewritten_links(
    rewritten: str,
    destination: str,
    expected: list[tuple[str, str]],
    reference_unchanged: Callable[[str], bool],
) -> None:
    actual: list[tuple[str, str]] = []

    def inspect(prefix: str, target: str) -> str:
        resolved = _resolved_target(destination, target)
        actual.append((resolved.path, resolved.suffix))
        return prefix

    map_markdown_links(rewritten, inspect, reference_unchanged=reference_unchanged)
    if actual != expected:
        raise ValueError(
            "Rewritten links no longer resolve to the intended destinations."
        )


class _AnchorParser(BoundedHTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.anchors: Counter[str] = Counter()
        self.hrefs: list[str] = []

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Count distinct IDs and anchor names per tag and collect normalized hrefs."""
        anchors: set[str] = set()
        for name, value in attrs:
            if not value:
                continue
            if name == "id" or (tag == "a" and name == "name"):
                anchors.add(value)
            elif tag == "a" and name == "href":
                self.hrefs.append(normalize_html_url(value))
        self.anchors.update(anchors)


def _html_anchors(blocks: list[Token]) -> _AnchorParser:
    parser = _AnchorParser()
    parse_html_tokens(blocks, parser)
    return parser


def _explicit_anchors(text: str) -> Counter[str]:
    if "<" not in text:
        return Counter()
    return _html_anchors(parse_markdown(text)).anchors


def _anchor_counts(text: str) -> Counter[str]:
    counts = _explicit_anchors(text)
    counts.update(_heading_anchors(_heading_slugs(text)))
    return counts


def _moved_heading_slugs(sections: tuple[MarkdownSection, ...]) -> Counter[str]:
    moved_anchors: Counter[str] = Counter()
    for section in sections:
        if _explicit_anchors(section.markdown):
            raise ValueError("An explicit HTML anchor cannot be safely relocated.")
        moved_anchors.update(_heading_slugs(section.markdown))
    if any(not slug or count != 1 for slug, count in moved_anchors.items()):
        raise ValueError("Ambiguous destination headings.")
    return moved_anchors


def _verify_heading_move(
    original: str, destination: str, moved_anchors: Counter[str]
) -> None:
    source_slugs = _heading_slugs(original)
    source_counts = Counter(source_slugs)
    destination_anchors = set(_anchor_counts(destination))
    source_ids = _heading_anchors(source_slugs)
    disambiguated_slugs = {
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
        & destination_anchors.union(disambiguated_slugs, _explicit_anchors(original))
        or remaining_ids != _heading_anchors(remaining_slugs)
    ):
        raise ValueError("A repeated heading would change a lesson anchor.")


def moved_link_targets(
    original: str,
    destination: str,
    source_path: str,
    destination_path: str,
    sections: tuple[MarkdownSection, ...],
) -> dict[tuple[str, str], str]:
    """Map each moved (source URI, heading slug) to its destination path.

    Raise ValueError for explicit anchors in moved sections, ambiguous headings,
    collisions or changes to the remaining headings' fragments.
    """
    moved_anchors = _moved_heading_slugs(sections)
    if not moved_anchors:
        return {}
    _verify_heading_move(original, destination, moved_anchors)
    source_uri = quote(source_path, safe="/")
    return {(source_uri, anchor): destination_path for anchor in moved_anchors}


def _heading_bindings(
    data: bytes, edits: tuple[MarkdownSection, ...]
) -> _HeadingBindings:
    """Map each fragment to its slug and position across revisions.

    Negative positions identify edited sections by one-based edit index.
    Repeated slugs there are ambiguous even if the section stays the same.
    Positive positions omit edited lines so unrelated line shifts compare equal.
    """
    headings = _headings(data.decode("utf-8-sig"))
    anchors = _heading_anchors(tuple(slug for _, slug in headings))
    bindings = {}
    for anchor, (line, slug) in zip(anchors, headings, strict=True):
        position = line
        for index, section in enumerate(edits, start=1):
            if section.line <= line <= section.end_line:
                position = -index
                break
            if section.end_line < line:
                position -= section.end_line - section.line + 1
        bindings[anchor] = (slug, position)
    return bindings


def _internal_links(
    snapshot: SourceSnapshot, path: str, text: str
) -> Iterator[tuple[str, str]]:
    if "[" not in text and "<" not in text:
        return
    blocks = parse_markdown(text)
    markdown = (
        str(child.attrs["href"])
        for block in blocks
        for child in block.children or ()
        if child.type == "link_open"
    )
    html = _html_anchors(blocks).hrefs if "<" in text else ()
    for href in chain(markdown, html):
        parsed = _relative_uri(href)
        if parsed is None or not parsed.fragment:
            continue
        destination = decode_unreserved(resolve_uri_path(path, parsed.path))
        if not destination.casefold().endswith(".md"):
            continue
        if snapshot.link_path(destination) is not None:
            yield destination, decode_memory_fragment(parsed.fragment)


def _introduced_links(
    snapshot: SourceSnapshot, revisions: dict[int, MarkdownSection]
) -> set[tuple[str, str]]:
    links: set[tuple[str, str]] = set()
    for index, section in revisions.items():
        introduced = Counter(_internal_links(snapshot, section.path, section.content))
        previous = snapshot.sections_by_path.get(section.path, ())
        if introduced and index < len(previous):
            introduced -= Counter(
                _internal_links(snapshot, section.path, previous[index].content)
            )
        links.update(introduced)
    return links


def verify_new_links(
    snapshot: SourceSnapshot,
    files: dict[str, bytes],
    revisions: dict[int, MarkdownSection],
) -> None:
    """Exempt only links retained by the same lesson at this publication prefix."""
    links = _introduced_links(snapshot, revisions)
    if not links:
        return

    @cache
    def corpus_path(uri: str) -> str | None:
        name = snapshot.link_path(uri)
        if name is None or name in files:
            return name
        target = snapshot.link_target(name)
        if target is None or target not in files:
            raise ValueError("A new link requires a missing memory file.")
        return target

    @cache
    def anchors(target: str) -> Counter[str]:
        return _anchor_counts(files[target].decode("utf-8-sig"))

    for destination, fragment in links:
        target = corpus_path(destination)
        if target is not None and anchors(target)[fragment] != 1:
            raise ValueError("A new link requires a unique memory anchor.")


@dataclass
class _AnchorChanges:
    affected: set[str] = field(default_factory=set)
    introduced: set[str] = field(default_factory=set)
    ambiguous: set[str] = field(default_factory=set)
    headings_changed: bool = False

    def compare_section(self, original: str, revised: str) -> None:
        """Record explicit anchor changes and headings needing a file-wide check."""
        previous_ids = _explicit_anchors(original)
        current_ids = _explicit_anchors(revised)
        self.affected.update(previous_ids - current_ids)
        self.introduced.update(current_ids - previous_ids)
        before = _heading_slugs(original)
        after = _heading_slugs(revised)
        self.headings_changed |= before != after
        self.ambiguous.update(
            slug
            for slug, count in (Counter(before) | Counter(after)).items()
            if count > 1
        )

    def compare_headings(
        self, source: bytes, old: _HeadingBindings, new: _HeadingBindings
    ) -> None:
        """Flag collisions with explicit IDs and changed or ambiguous bindings."""
        if assigned := new.keys() - old.keys():
            existing_ids = _explicit_anchors(source.decode("utf-8-sig"))
            self.affected.update(assigned.intersection(existing_ids))
        for key, binding in old.items():
            slug, position = binding
            if new.get(key) != binding or (position < 0 and slug in self.ambiguous):
                self.affected.add(key)


def verify_revision_anchors(
    snapshot: SourceSnapshot,
    files: dict[str, bytes],
    path: str,
    revisions: dict[int, MarkdownSection],
) -> None:
    """Protect links against removal or reassignment anywhere in the combined file."""
    if path not in snapshot.sections_by_path:
        return
    previous = snapshot.sections_by_path[path]
    changes = _AnchorChanges()
    for index, revised in revisions.items():
        original = previous[index].markdown if index < len(previous) else ""
        changes.compare_section(original, revised.markdown)
    source = next(file for file in snapshot.files if file.path == path)
    if changes.introduced:
        existing = _anchor_counts(source.data.decode("utf-8-sig"))
        changes.affected.update(changes.introduced.intersection(existing))
    if changes.headings_changed or changes.ambiguous:
        indices = sorted(revisions)
        originals = tuple(previous[i] for i in indices if i < len(previous))
        old = _heading_bindings(source.data, originals)
        new = _heading_bindings(files[path], tuple(revisions[i] for i in indices))
        changes.compare_headings(source.data, old, new)
    if changes.affected:
        _verify_incoming_links(snapshot, files, source, changes.affected)


def _verify_incoming_links(
    snapshot: SourceSnapshot,
    files: dict[str, bytes],
    source: SourceFile,
    changed: set[str],
) -> None:
    uri = quote(source.path, safe="/")
    affected = moved_target_lookup(
        snapshot, source, {(uri, key): source.path for key in changed}
    )
    for referring_path, content in files.items():
        for destination, fragment in _internal_links(
            snapshot, referring_path, content.decode("utf-8-sig")
        ):
            if affected(destination, fragment):
                raise ValueError("Publication would change a linked anchor.")


def verify_destination_anchors(
    proposed: str, moves: dict[tuple[str, str], str]
) -> None:
    """Raise ValueError unless each moved slug keeps a unique, unsuffixed heading ID.
    moved_link_targets checks separately for collisions with explicit HTML anchors.
    """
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

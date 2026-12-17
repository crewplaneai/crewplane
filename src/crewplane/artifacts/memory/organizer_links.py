"""Validate Markdown anchors and preserve link targets during topic moves."""

import re
from collections import Counter
from collections.abc import Callable, Iterator
from functools import cache
from itertools import chain
from urllib.parse import quote, urlsplit

from markdown_it.common.utils import unescapeAll
from markdown_it.token import Token

from crewplane.core.memory.generated_evidence import refresh_rebased_evidence
from crewplane.core.memory.markdown import (
    BoundedHTMLParser,
    check_css_relocation,
    map_markdown_links,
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


def moved_target_lookup(
    snapshot: SourceSnapshot, source: SourceFile, moves: dict[tuple[str, str], str]
) -> FindMovedTarget:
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
        return find_moved(path, decode_memory_fragment(parsed.fragment))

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


class _AnchorParser(BoundedHTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.anchors: Counter[str] = Counter()
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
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
    for block in blocks:
        for token in chain((block,), block.children or ()):
            if token.type in {"html_block", "html_inline"}:
                parser.feed(token.content)
                parser.close()
                parser.reset()
    return parser


def _explicit_anchors(text: str) -> Counter[str]:
    if "<" not in text:
        return Counter()
    return _html_anchors(parse_markdown(text)).anchors


def _anchor_counts(text: str) -> Counter[str]:
    counts = _explicit_anchors(text)
    counts.update(_heading_anchors(_heading_slugs(text)))
    return counts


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
    if not moved_anchors:
        return {}
    if any(not anchor or count != 1 for anchor, count in moved_anchors.items()):
        raise ValueError("Ambiguous destination headings.")
    source_slugs = _heading_slugs(original)
    source_counts = Counter(source_slugs)
    destination_anchors = set(_anchor_counts(destination))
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
        & destination_anchors.union(changed_ids, _explicit_anchors(original))
        or remaining_ids != _heading_anchors(remaining_slugs)
    ):
        raise ValueError("A repeated heading would change a lesson anchor.")
    source_uri = quote(source_path, safe="/")
    return {(source_uri, anchor): destination_path for anchor in moved_anchors}


def _heading_bindings(
    data: bytes, edits: tuple[MarkdownSection, ...]
) -> dict[str, tuple[str, int]]:
    """Identify headings by edited span or by line outside all edited spans."""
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
        parsed = urlsplit(href)
        if not parsed.fragment or parsed.scheme or href.startswith("/"):
            continue
        destination = decode_unreserved(resolve_uri_path(path, parsed.path))
        if not destination.casefold().endswith(".md"):
            continue
        if snapshot.link_path(destination) is not None:
            yield destination, decode_memory_fragment(parsed.fragment)


def verify_new_links(
    snapshot: SourceSnapshot,
    files: dict[str, bytes],
    revisions: dict[int, MarkdownSection],
) -> None:
    """Exempt only links retained by the same lesson at this publication prefix."""
    links: set[tuple[str, str]] = set()
    for index, section in revisions.items():
        introduced = Counter(_internal_links(snapshot, section.path, section.content))
        previous = snapshot.sections_by_path.get(section.path, ())
        if introduced and index < len(previous):
            introduced -= Counter(
                _internal_links(snapshot, section.path, previous[index].content)
            )
        links.update(introduced)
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
    changed: set[str] = set()
    introduced: set[str] = set()
    ambiguous: set[str] = set()
    headings_changed = False
    for index, revised in revisions.items():
        original = previous[index].markdown if index < len(previous) else ""
        previous_ids = _explicit_anchors(original)
        current_ids = _explicit_anchors(revised.markdown)
        changed.update(previous_ids - current_ids)
        introduced.update(current_ids - previous_ids)
        before = _heading_slugs(original)
        after = _heading_slugs(revised.markdown)
        headings_changed |= before != after
        ambiguous.update(
            slug
            for slug, count in (Counter(before) | Counter(after)).items()
            if count > 1
        )
    source = next(file for file in snapshot.files if file.path == path)
    if introduced:
        changed.update(
            introduced.intersection(_anchor_counts(source.data.decode("utf-8-sig")))
        )
    if headings_changed or ambiguous:
        indices = sorted(revisions)
        originals = tuple(previous[i] for i in indices if i < len(previous))
        old = _heading_bindings(source.data, originals)
        new = _heading_bindings(files[path], tuple(revisions[i] for i in indices))
        if assigned := new.keys() - old.keys():
            existing_ids = _explicit_anchors(source.data.decode("utf-8-sig"))
            changed.update(assigned.intersection(existing_ids))
        for key, (slug, position) in old.items():
            if new.get(key) != (slug, position) or (position < 0 and slug in ambiguous):
                changed.add(key)
    if not changed:
        return
    uri = quote(source.path, safe="/")
    affected = moved_target_lookup(
        snapshot, source, {(uri, key): source.path for key in changed}
    )
    for path, content in files.items():
        for destination, fragment in _internal_links(
            snapshot, path, content.decode("utf-8-sig")
        ):
            if affected(destination, fragment):
                raise ValueError("Publication would change a linked anchor.")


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

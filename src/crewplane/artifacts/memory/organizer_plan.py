"""Plan a Markdown topic move and verify the resulting lesson contents."""

import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import PurePosixPath

from crewplane.core.memory.learning import LearningOutcome
from crewplane.core.memory.markdown import markdown_lines, parse_markdown
from crewplane.core.memory.project import MEMORY_TITLE, canonical_markdown
from crewplane.core.memory.section_models import section_contents
from crewplane.core.memory.sections import (
    NAV_END,
    NAV_START,
    MarkdownSection,
    navigation_span,
    section_markdown,
)

from .organizer_links import (
    FindMovedTarget,
    heading_slug,
    moved_link_targets,
    moved_target_lookup,
    navigation_link,
    rewrite_links,
    verify_destination_anchors,
)
from .snapshot import SourceSnapshot

_ROOT_CHARACTER_THRESHOLD = 12_000
_ROOT_SECTION_THRESHOLD = 20
_NON_ROOT_CHARACTER_THRESHOLD = 28_000
_MIN_NEW_TOPIC_SECTIONS = 4


@dataclass(frozen=True)
class Move:
    """Move ordered sections from one memory-relative Markdown path to another."""

    source: str
    destination: str
    sections: tuple[MarkdownSection, ...]


def choose_move(
    snapshot: SourceSnapshot,
    outcome: LearningOutcome,
    inventory: dict[str, tuple[MarkdownSection, ...]],
    root_path: str,
) -> Move | None:
    """Return the first eligible topic move, or None when none qualifies.

    Consider sources in snapshot order and their topic groups from largest to
    smallest, using first appearance to break ties. A topic with multiple
    matching destinations is not eligible for a move.
    """
    saved_topics = {
        p.markdown: p.topic
        for p in outcome.proposals
        if p.disposition == "saved" and p.topic
    }
    for file in snapshot.files:
        sections = inventory[file.path]
        characters = len(file.data.decode())
        if file.path == root_path:
            large = (
                characters > _ROOT_CHARACTER_THRESHOLD
                or len(sections) >= _ROOT_SECTION_THRESHOLD
            )
        else:
            large = characters > _NON_ROOT_CHARACTER_THRESHOLD
            if not large:
                continue
        for slug, group in _ranked_topic_groups(sections, saved_topics):
            matches = _matching_destinations(slug, file.path, inventory)
            if len(matches) > 1:
                continue
            if not matches and (not large or len(group) < _MIN_NEW_TOPIC_SECTIONS):
                continue
            destination = matches[0] if matches else slug + ".md"
            if destination != file.path and canonical_markdown(destination):
                return Move(file.path, destination, tuple(group))
    return None


def _ranked_topic_groups(
    sections: tuple[MarkdownSection, ...], saved_topics: dict[str, str]
) -> list[tuple[str, list[MarkdownSection]]]:
    groups: dict[str, list[MarkdownSection]] = defaultdict(list)
    for section in sections:
        if not section.headings or not section.markdown.startswith("#"):
            continue
        topic = _resolve_topic(section, saved_topics)
        if topic and (slug := heading_slug(topic)):
            groups[slug].append(section)
    return sorted(groups.items(), key=lambda item: -len(item[1]))


def _resolve_topic(
    section: MarkdownSection, saved_topics: dict[str, str]
) -> str | None:
    if topic := saved_topics.get(section.markdown):
        return topic
    if match := re.search(r"^Topic: ([^\r\n]+)$", section.markdown, re.MULTILINE):
        return match[1]
    parents = section.headings[:-1]
    if parents and (parent := parents[-1]).casefold() != MEMORY_TITLE.casefold():
        return parent
    return None


def _matching_destinations(
    slug: str, source: str, inventory: dict[str, tuple[MarkdownSection, ...]]
) -> list[str]:
    matches = []
    for path, entries in inventory.items():
        if path == source:
            continue
        if heading_slug(PurePosixPath(path).stem) == slug or any(
            s.headings and heading_slug(s.headings[0]) == slug for s in entries
        ):
            matches.append(path)
    return matches


def plan_move(
    snapshot: SourceSnapshot,
    move: Move,
    previous_sections: dict[str, tuple[MarkdownSection, ...]],
    parsed: dict[str, tuple[MarkdownSection, ...]],
    root_path: str,
) -> tuple[dict[str, bytes], FindMovedTarget]:
    """Verify a move and return replacement bytes and a moved-link resolver.

    Compare the copy and source removal against the input previous_sections;
    do not alter that inventory or write replacement files. The resolver maps
    links to moved anchors to their new paths, including for caller-side repairs.
    Add to the parsed output cache only when the final destination matches the
    validated copy after link repairs and root navigation rendering.
    """
    files = {f.path: f.data.decode() for f in snapshot.files}
    original = files[move.source]
    destination = files.get(move.destination, "")
    moves = moved_link_targets(
        original, destination, move.source, move.destination, move.sections
    )
    source = next(file for file in snapshot.files if file.path == move.source)
    find_moved = moved_target_lookup(snapshot.project_root, source, moves)
    proposed, reparsed = _copy_and_validate_destination(
        destination, move, moves, previous_sections, find_moved
    )
    files[move.destination] = proposed
    files[move.source] = _remove_and_validate_source(original, move, previous_sections)
    for path, content in files.items():
        files[path] = rewrite_links(content, path, path, find_moved)
    files[root_path] = _render_navigation(
        files[root_path], sorted(path for path in files if path != root_path)
    )
    if files[move.destination] == proposed:
        parsed[move.destination] = reparsed
    return {p: value.encode() for p, value in files.items()}, find_moved


def _copy_and_validate_destination(
    destination: str,
    move: Move,
    moves: dict[tuple[str, str], str],
    previous_sections: dict[str, tuple[MarkdownSection, ...]],
    find_moved: FindMovedTarget,
) -> tuple[str, tuple[MarkdownSection, ...]]:
    additions = [
        rewrite_links(s.content, move.source, move.destination, find_moved)
        for s in move.sections
    ]
    prefix = destination + ("\n\n" if destination else "")
    proposed = prefix + "\n\n".join(additions) + "\n"
    verify_destination_anchors(proposed, moves)
    reparsed = section_markdown(move.destination, proposed.encode())
    first_new_line = len(markdown_lines(prefix)) + 1
    existing = tuple(s for s in reparsed if s.line < first_new_line)
    if section_contents(existing) != section_contents(
        previous_sections.get(move.destination, ())
    ):
        raise ValueError("Copying lessons would change existing destination sections.")
    meanings = {
        (s.meaning, s.checks_complete) for s in reparsed if s.line >= first_new_line
    }
    if any((s.meaning, s.checks_complete) not in meanings for s in move.sections):
        raise ValueError("Inherited scope or evidence targets would change.")
    return proposed, reparsed


def _remove_and_validate_source(
    original: str,
    move: Move,
    previous_sections: dict[str, tuple[MarkdownSection, ...]],
) -> str:
    remaining = _remove_sections(original, move.sections)
    moved_lines = {section.line for section in move.sections}
    retained = section_markdown(move.source, remaining.encode())
    if [_retained_section_content(s) for s in retained] != [
        _retained_section_content(s)
        for s in previous_sections[move.source]
        if s.line not in moved_lines
    ]:
        raise ValueError(
            "Removing the moved sections would change the remaining lessons."
        )
    return remaining


def _retained_section_content(
    section: MarkdownSection,
) -> tuple[tuple[str, ...], str, bool]:
    return section.headings, section.content, section.checks_complete


def _render_navigation(root: str, destinations: list[str]) -> str:
    block = (
        NAV_START
        + "\n"
        + "\n".join(navigation_link(p) for p in destinations)
        + "\n"
        + NAV_END
    )
    span = navigation_span(parse_markdown(root))
    if span:
        lines = markdown_lines(root)
        return "".join((*lines[: span[0]], block + "\n", *lines[span[1] :]))
    return root + "\n\n" + block + "\n"


def _remove_sections(text: str, sections: tuple[MarkdownSection, ...]) -> str:
    lines = markdown_lines(text)
    chunks: list[str] = []
    end = 0
    for section in sorted(sections, key=lambda item: item.line):
        start = section.line - 1
        following = start + len(markdown_lines(section.markdown))
        if (
            start < end
            or "".join(lines[start:following]).rstrip("\r\n") != section.markdown
        ):
            raise ValueError("Section boundaries cannot be preserved.")
        chunks.extend(lines[end:start])
        end = following
    chunks.extend(lines[end:])
    return "".join(chunks)

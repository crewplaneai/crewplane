"""Plan a Markdown topic move and verify the resulting lesson contents."""

from collections import defaultdict
from dataclasses import dataclass
from pathlib import PurePosixPath

from crewplane.core.memory.markdown import markdown_lines
from crewplane.core.memory.models import digest_payload
from crewplane.core.memory.project import canonical_markdown
from crewplane.core.memory.section_models import section_contents
from crewplane.core.memory.sections import MarkdownSection, section_markdown

from .organizer_links import (
    FindMovedTarget,
    heading_slug,
    moved_link_targets,
    moved_target_lookup,
    rewrite_links,
    verify_destination_anchors,
)
from .snapshot import SourceSnapshot, markdown_encoding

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
    inventory: dict[str, tuple[MarkdownSection, ...]],
    root_path: str,
    topics: dict[tuple[str, str], str],
) -> Move | None:
    """Return the first eligible topic move, or None when none qualifies.

    Consider sources in snapshot order and their topic groups from largest to
    smallest, using first appearance to break ties. A topic with multiple
    matching destinations is not eligible for a move.
    """
    destination_topics: dict[str, set[str]] = defaultdict(set)
    for revision, topic in topics.items():
        destination_topics[revision[0]].add(topic.casefold())
    for file in snapshot.files:
        sections = inventory[file.path]
        characters = len(file.data.decode("utf-8-sig"))
        if file.path == root_path:
            large = (
                characters > _ROOT_CHARACTER_THRESHOLD
                or len(sections) >= _ROOT_SECTION_THRESHOLD
            )
        else:
            large = characters > _NON_ROOT_CHARACTER_THRESHOLD
            if not large:
                continue
        for slug, topic, group in _ranked_topic_groups(sections, topics):
            if file.path != root_path and slug == heading_slug(
                PurePosixPath(file.path).stem
            ):
                continue
            matches = _matching_destinations(slug, file.path, inventory)
            if len(matches) > 1 or any(
                destination_topics[path] - {topic} for path in matches
            ):
                continue
            if not matches and (not large or len(group) < _MIN_NEW_TOPIC_SECTIONS):
                continue
            destination = matches[0] if matches else slug + ".md"
            if destination != file.path and canonical_markdown(destination):
                return Move(file.path, destination, tuple(group))
    return None


def _ranked_topic_groups(
    sections: tuple[MarkdownSection, ...], topics: dict[tuple[str, str], str]
) -> list[tuple[str, str, list[MarkdownSection]]]:
    groups: dict[str, dict[str, list[MarkdownSection]]] = defaultdict(dict)
    for section in sections:
        topic = topics.get((section.path, digest_payload(section.content)))
        if topic and (slug := heading_slug(topic)):
            groups[slug].setdefault(topic.casefold(), []).append(section)
    # Distinct topic labels can collide when punctuation is removed for filenames.
    unambiguous = (
        (slug, *next(iter(variants.items())))
        for slug, variants in groups.items()
        if len(variants) == 1
    )
    return sorted(unambiguous, key=lambda item: -len(item[2]))


def _matching_destinations(
    slug: str, source: str, inventory: dict[str, tuple[MarkdownSection, ...]]
) -> list[str]:
    matches = []
    for path in inventory:
        if path == source:
            continue
        if heading_slug(PurePosixPath(path).stem) == slug:
            matches.append(path)
    return matches


def plan_move(
    snapshot: SourceSnapshot,
    move: Move,
    previous_sections: dict[str, tuple[MarkdownSection, ...]],
    parsed: dict[str, tuple[MarkdownSection, ...]],
) -> tuple[dict[str, bytes], FindMovedTarget]:
    """Verify a move and return replacement bytes and a moved-link resolver.

    Compare the copy and source removal against the input previous_sections;
    do not alter that inventory or write replacement files. The resolver maps
    links to moved anchors to their new paths, including for caller-side repairs.
    Add to the parsed output cache only when the final destination matches the
    validated copy after link repairs.
    """
    encodings = {f.path: markdown_encoding(f.data) for f in snapshot.files}
    encodings.setdefault(move.destination, "utf-8")
    files = {f.path: f.data.decode(encodings[f.path]) for f in snapshot.files}
    original = files[move.source]
    destination = files.get(move.destination, "")
    moves = moved_link_targets(
        original, destination, move.source, move.destination, move.sections
    )
    source = next(file for file in snapshot.files if file.path == move.source)
    find_moved = moved_target_lookup(snapshot, source, moves)
    proposed, reparsed = _copy_and_validate_destination(
        destination,
        move,
        moves,
        previous_sections,
        find_moved,
        encodings[move.destination],
    )
    files[move.destination] = proposed
    files[move.source] = _remove_and_validate_source(original, move, previous_sections)
    for path, content in files.items():
        files[path] = rewrite_links(content, path, path, find_moved)
    if files[move.destination] == proposed:
        parsed[move.destination] = reparsed
    return {p: value.encode(encodings[p]) for p, value in files.items()}, find_moved


def _copy_and_validate_destination(
    destination: str,
    move: Move,
    moves: dict[tuple[str, str], str],
    previous_sections: dict[str, tuple[MarkdownSection, ...]],
    find_moved: FindMovedTarget,
    encoding: str,
) -> tuple[str, tuple[MarkdownSection, ...]]:
    additions = [
        rewrite_links(s.content, move.source, move.destination, find_moved)
        for s in move.sections
    ]
    prefix = destination + ("\n\n" if destination else "")
    proposed = prefix + "\n\n".join(additions) + "\n"
    verify_destination_anchors(proposed, moves)
    reparsed = section_markdown(move.destination, proposed.encode(encoding))
    first_new_line = len(markdown_lines(prefix)) + 1
    existing = tuple(s for s in reparsed if s.line < first_new_line)
    previous = previous_sections.get(move.destination, ())
    if section_contents(existing) != section_contents(previous) or any(
        old.context_digest != new.context_digest
        for old, new in zip(previous, existing, strict=True)
    ):
        raise ValueError("Copying lessons would change existing destination sections.")
    copied = reparsed[len(existing) :]
    if [(s.meaning, s.checks_complete) for s in copied] != [
        (s.meaning, s.checks_complete) for s in move.sections
    ]:
        raise ValueError("Copying lessons would change their order or meaning.")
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
) -> tuple[tuple[str, ...], str, str | None, bool]:
    return (
        section.headings,
        section.content,
        section.context_digest,
        section.checks_complete,
    )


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

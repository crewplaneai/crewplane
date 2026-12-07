"""Plan a Markdown topic move and verify the resulting lesson contents."""

import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import PurePosixPath

from crewplane.core.memory.learning import LearningOutcome
from crewplane.core.memory.markdown import markdown_lines, parse_markdown
from crewplane.core.memory.project import canonical_markdown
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


@dataclass(frozen=True)
class Move:
    source: str
    destination: str
    sections: tuple[MarkdownSection, ...]


def choose_move(
    snapshot: SourceSnapshot,
    outcome: LearningOutcome,
    inventory: dict[str, tuple[MarkdownSection, ...]],
    root_path: str,
) -> Move | None:
    tags = {
        p.markdown: p.topic
        for p in outcome.proposals
        if p.disposition == "saved" and p.topic
    }
    for file in snapshot.files:
        sections = inventory[file.path]
        if file.path == root_path:
            large = len(file.data.decode()) > 12000 or len(sections) >= 20
        else:
            large = len(file.data.decode()) > 28000
            if not large:
                continue
        groups: dict[str, list[MarkdownSection]] = defaultdict(list)
        for s in sections:
            if not s.headings or not s.markdown.startswith("#"):
                continue
            parents = s.headings[:-1]
            topic = tags.get(s.markdown)
            if not topic:
                match = re.search(r"^Topic: ([^\r\n]+)$", s.markdown, re.MULTILINE)
                topic = (
                    match[1]
                    if match
                    else (
                        parents[-1]
                        if parents and parents[-1].casefold() != "project memory"
                        else None
                    )
                )
            if topic and (slug := heading_slug(topic)):
                groups[slug].append(s)
        for slug, group in sorted(groups.items(), key=lambda item: -len(item[1])):
            matches = [
                path
                for path, entries in inventory.items()
                if path != file.path
                and (
                    heading_slug(PurePosixPath(path).stem) == slug
                    or any(
                        s.headings and heading_slug(s.headings[0]) == slug
                        for s in entries
                    )
                )
            ]
            if len(matches) > 1 or (not matches and (not large or len(group) < 4)):
                continue
            dest = matches[0] if matches else slug + ".md"
            if dest != file.path and canonical_markdown(dest):
                return Move(file.path, dest, tuple(group))
    return None


def plan_move(
    snapshot: SourceSnapshot,
    move: Move,
    previous_sections: dict[str, tuple[MarkdownSection, ...]],
    parsed: dict[str, tuple[MarkdownSection, ...]],
    root_path: str,
) -> tuple[dict[str, bytes], FindMovedTarget]:
    files = {f.path: f.data.decode() for f in snapshot.files}
    original = files[move.source]
    destination = files.get(move.destination, "")
    sections = move.sections
    moves = moved_link_targets(
        original, destination, move.source, move.destination, sections
    )
    source = next(file for file in snapshot.files if file.path == move.source)
    find_moved = moved_target_lookup(snapshot.project_root, source, moves)
    additions = [
        rewrite_links(s.content, move.source, move.destination, find_moved)
        for s in sections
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
    if any((s.meaning, s.checks_complete) not in meanings for s in sections):
        raise ValueError("Inherited scope or evidence targets would change.")
    files[move.destination] = proposed
    remaining = _remove_sections(original, sections)
    moved_lines = {section.line for section in sections}
    retained = section_markdown(move.source, remaining.encode())
    if [(s.headings, s.content, s.checks_complete) for s in retained] != [
        (s.headings, s.content, s.checks_complete)
        for s in previous_sections[move.source]
        if s.line not in moved_lines
    ]:
        raise ValueError(
            "Removing the moved sections would change the remaining lessons."
        )
    files[move.source] = remaining
    for path, content in files.items():
        files[path] = rewrite_links(content, path, path, find_moved)
    root = files[root_path]
    destinations = sorted(path for path in files if path != root_path)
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
        files[root_path] = "".join((*lines[: span[0]], block + "\n", *lines[span[1] :]))
    else:
        files[root_path] = root + "\n\n" + block + "\n"
    if files[move.destination] == proposed:
        parsed[move.destination] = reparsed
    return {p: value.encode() for p, value in files.items()}, find_moved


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

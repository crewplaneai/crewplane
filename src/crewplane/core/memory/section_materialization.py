"""Prepare authored source and materialize sections with rebased delivery."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .heading_tokens import procedure_tree
from .markdown import (
    markdown_lines,
    parse_markdown,
    reference_definitions,
    reference_labels,
    reference_target,
    reference_target_size,
)
from .markdown_delivery import inline_evidence_links
from .markdown_evidence import has_inline_evidence
from .section_models import MarkdownSection
from .section_scope import (
    HeadingScope,
    covers_check_scopes,
    deduplicate_preamble,
    lesson_spans,
    navigation_span,
    place_shared_checks,
    render_scope_spans,
)

if TYPE_CHECKING:
    from .heading_tree import Heading, HeadingTree
    from .markdown import ReferenceDefinition
    from .section_models import SectionBudget


@dataclass
class SectionDraft:
    """Current authored text, heading, and reference bookkeeping."""

    level: int = 0
    title: str = ""
    header: str = ""
    start: int = 1
    lines: list[str] = field(default_factory=list)
    has_introduction: bool = False
    labels: set[str] = field(default_factory=set)
    definitions: set[str] = field(default_factory=set)
    copied_spans: list[tuple[int, int]] = field(default_factory=list)


@dataclass(frozen=True)
class SectionSource:
    """Raw document identity, authored lines, and parsed reference metadata."""

    path: str
    source_hash: str
    lines: list[str]
    references: dict[str, ReferenceDefinition]
    reference_sizes: dict[str, int]
    labels_by_line: dict[int, set[str]]
    definitions_by_line: dict[int, set[str]]

    def collect_references(self, draft: SectionDraft, first: int, last: int) -> None:
        if self.references:
            for line in range(first, last):
                draft.labels.update(self.labels_by_line.get(line, ()))
                draft.definitions.update(self.definitions_by_line.get(line, ()))


@dataclass(frozen=True)
class SectionDocument:
    source: SectionSource
    headings: dict[int, Heading]
    tree: HeadingTree
    required_ends: list[tuple[int, int | None]]
    navigation: tuple[int, int] | None
    first_heading: int
    empty_comment_lines: set[int]
    preamble_comment_lines: set[int]


def parse_section_document(path: str, source_hash: str, text: str) -> SectionDocument:
    """Index authored lines, heading boundaries, and the document's references."""
    env: dict[str, object] = {}
    blocks = parse_markdown(text, env)
    references = reference_definitions(env)
    reference_sizes = {
        label: len(label.encode())
        + 5
        + reference_target_size(ref["href"], ref["title"])
        for label, ref in references.items()
    }
    definitions_by_line: dict[int, set[str]] = {}
    for label, definition in references.items():
        definitions_by_line.setdefault(definition["map"][0], set()).add(label)
    labels_by_line: dict[int, set[str]] = {}
    source_lines = markdown_lines(text)
    empty_comment_lines: set[int] = set()
    preamble_comment_lines: set[int] = set()
    navigation = navigation_span(blocks)
    procedure_blocks = blocks
    if navigation:
        blocks = [
            token
            for token in blocks
            if token.map is None or not navigation[0] <= token.map[0] < navigation[1]
        ]
    headings, tree, required_ends = procedure_tree(
        procedure_blocks, source_lines, list(lesson_spans(blocks)), navigation
    )
    first_heading = next(iter(headings), len(source_lines))
    for token in blocks:
        if (
            references
            and token.type == "inline"
            and token.map is not None
            and (used := set(reference_labels(token)))
        ):
            labels_by_line.setdefault(token.map[0], set()).update(used)
        if token.map is None or token.level != 0 or token.type != "html_block":
            continue
        first, last = token.map
        if re.fullmatch(r"<!--\s*-->\s*", token.content):
            empty_comment_lines.update(range(first, last))
        elif first < first_heading and re.fullmatch(
            r"\s*(?:<!--(?>.*?-->)\s*)+", token.content, re.DOTALL
        ):
            preamble_comment_lines.update(range(first, last))
    source = SectionSource(
        path,
        source_hash,
        source_lines,
        references,
        reference_sizes,
        labels_by_line,
        definitions_by_line,
    )
    return SectionDocument(
        source,
        headings,
        tree,
        required_ends,
        navigation,
        first_heading,
        empty_comment_lines,
        preamble_comment_lines,
    )


def place_preamble_checks(
    source: SectionSource,
    draft: SectionDraft,
    inherited: list[HeadingScope],
    tree: HeadingTree,
    markdown: str,
) -> tuple[str, list[tuple[int, int]]]:
    """Place shared checks before delivery and update inherited scope in place."""
    section_spans = draft.copied_spans
    if not tree.preamble_checks:
        return markdown, section_spans
    preamble = next(
        (scope for scope in inherited if not scope.level and not scope.start), None
    )
    if preamble is None:
        return markdown, section_spans
    section_spans = place_shared_checks(
        preamble, draft.copied_spans, tree.preamble_check_spans
    )
    if section_spans is not draft.copied_spans:
        markdown = render_scope_spans(section_spans, source.lines)
        for first, last in section_spans:
            source.collect_references(draft, first, last)
    deduplicate_preamble(
        inherited,
        section_spans,
        tree.preamble_check_spans,
        source.lines,
        source.labels_by_line,
        source.definitions_by_line,
    )
    return markdown, section_spans


def _render_reference(label: str, definition: ReferenceDefinition) -> str:
    return f"[{label}]: {reference_target(definition['href'], definition['title'])}"


def materialize_section(
    source: SectionSource,
    draft: SectionDraft,
    parents: list[HeadingScope],
    inherited: list[HeadingScope],
    markdown: str,
    spans: list[tuple[int, int]],
    required_ends: list[tuple[int, int | None]],
    budget: SectionBudget,
) -> MarkdownSection:
    """Reserve authored content before constructing it, then charge separate delivery."""
    used = draft.labels.union(*(scope.labels for scope in inherited))
    visible = draft.definitions.union(*(scope.definitions for scope in inherited))
    missing = sorted(used - visible)
    budget.charge(
        256
        + len(source.path.encode())
        + len(markdown.encode())
        + len(draft.title.encode())
        + sum(scope.size for scope in inherited)
        + 2 * max(0, len(inherited) - 1)
        + sum(source.reference_sizes[label] for label in missing)
        - bool(missing)
    )
    section = MarkdownSection(
        path=source.path,
        line=draft.start,
        source_hash=source.source_hash,
        headings=tuple(scope.title for scope in parents if scope.title)
        + ((draft.title,) if draft.title else ()),
        scope="\n\n".join(scope.text for scope in inherited),
        checks_complete=covers_check_scopes(spans, inherited, required_ends),
        markdown=markdown,
        references="\n".join(
            _render_reference(label, source.references[label]) for label in missing
        ),
    )
    content = section.content
    if has_inline_evidence(content) or (source.references and "[" in content):
        delivery_size, delivery = inline_evidence_links(
            source.path, content, source.references, budget.remaining
        )
        if delivery != content:
            budget.charge(delivery_size)
            section = section.model_copy(update={"delivery": delivery})
    return section


def ancestor_scope(
    draft: SectionDraft,
    headings: dict[int, Heading],
    markdown: str,
    section_spans: list[tuple[int, int]],
    named: tuple[int, ...],
    has_preamble_comments: bool,
) -> HeadingScope:
    """Record the full inherited scope or only its heading when it has no body."""
    spans = tuple(section_spans)
    size = len(markdown.encode()) + len(draft.title.encode())
    if (
        not draft.has_introduction
        and not named
        and (draft.level or not has_preamble_comments or not markdown.strip())
    ):
        markdown = draft.header.rstrip("\r\n")
        size = len(markdown.encode()) + len(draft.title.encode())
        spans = (
            ((draft.start - 1, headings[draft.start - 1].end),) if draft.header else ()
        )
    return HeadingScope(
        draft.level,
        draft.title,
        draft.start - 1,
        markdown,
        size,
        frozenset(draft.labels),
        frozenset(draft.definitions),
        spans,
    )

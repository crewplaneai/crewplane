"""Collect procedure headings and list instructions from CommonMark tokens."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from . import heading_list_checks as _heading_list_checks
from .check_matching import CheckReference
from .check_requests import following_check_reference
from .generated_evidence import verified_evidence_spans
from .heading_tree import CHECK_HEADING, Heading, classify_headings
from .section_scope import shared_scope_kind

if TYPE_CHECKING:
    from markdown_it.token import Token

    from .check_matching import CheckItem
    from .heading_list_checks import ListCheck
    from .heading_tree import HeadingTree

_RESTRICTION_DIRECTION = re.compile(r"\b(?:above|below)\b", re.IGNORECASE)
visible_heading = _heading_list_checks.visible_heading


@dataclass
class _ProcedureHeadings:
    count_origins: dict[int, int]
    headings: dict[int, Heading] = field(default_factory=dict)
    references: dict[int, CheckReference] = field(default_factory=dict)
    numbered_scopes: list[tuple[int, bool]] = field(default_factory=list)
    steps: list[int] = field(default_factory=list)
    platform_headings: list[int] = field(default_factory=list)
    current: int = -1
    preamble_line: int | None = None
    platform_sections: set[int] = field(default_factory=set)
    restriction_prose: dict[int, dict[int, list[str]]] = field(default_factory=dict)
    check_items: dict[int, list[CheckItem]] = field(default_factory=dict)
    substantive: set[int] = field(default_factory=set)
    excluded_level: int | None = None
    heading_prerequisites: dict[int, CheckReference] = field(default_factory=dict)
    list_prerequisites: dict[int, CheckReference] = field(default_factory=dict)

    def forward_reference(self, prose: str, line: int) -> CheckReference | None:
        reference = following_check_reference(prose, line)
        if reference is not None:
            reference.coalesce_counts(self.count_origins)
        return reference

    def add_heading(self, index: int, end: int, level: int, inline: Token) -> None:
        self.current = index
        visible = visible_heading(inline)
        while self.numbered_scopes and self.numbered_scopes[-1][0] >= level:
            self.numbered_scopes.pop()
        numbered_steps = bool(self.numbered_scopes and self.numbered_scopes[-1][1])
        heading = Heading.from_inline(level, end, inline, visible, numbered_steps)
        self.numbered_scopes.append((level, heading.introduces_numbered_steps))
        self.headings[index] = heading
        while self.steps and self.headings[self.steps[-1]].level >= level:
            self.steps.pop()
        while (
            self.platform_headings
            and self.headings[self.platform_headings[-1]].level >= level
        ):
            self.platform_headings.pop()
        if self.excluded_level is not None and level <= self.excluded_level:
            self.excluded_level = None
        if heading.auxiliary and self.excluded_level is None:
            self.excluded_level = level
        if self.excluded_level is not None:
            return
        if heading.step is not None:
            self.steps.append(index)
        if heading.is_platform:
            self.platform_headings.append(index)
        self._route_heading_reference(index, visible)

    def _route_heading_reference(self, index: int, visible: str) -> None:
        title = visible.lstrip()
        if label := CHECK_HEADING.match(title):
            if reference := self.forward_reference(title[label.end() :], index):
                self.heading_prerequisites[index] = reference
        else:
            self.add_reference(index, self.forward_reference(title, index))

    def add_reference(self, heading: int, reference: CheckReference | None) -> None:
        if reference is None:
            return
        if heading in self.references:
            self.references[heading].extend(reference)
        else:
            self.references[heading] = reference

    def mark_substantive(self) -> None:
        self.substantive.add(self.current)
        if (heading := self.headings.get(self.current)) and heading.is_platform:
            self.platform_sections.add(self.current)

    def record_restriction_prose(self, prose: str) -> None:
        if self.platform_headings and _RESTRICTION_DIRECTION.search(prose):
            platform = self.platform_headings[-1]
            level = self.headings[self.current].level
            by_level = self.restriction_prose.setdefault(platform, {})
            by_level.setdefault(level, []).append(" ".join(prose.casefold().split()))

    def add_prose(
        self, token: Token, line: int, check: ListCheck | None, quoted: bool
    ) -> None:
        if self.excluded_level is not None:
            return
        prose = visible_heading(token)
        heading = self.headings.get(self.current)
        if heading is None:
            self._add_preamble_prose(prose, line, check)
            return
        self._add_heading_prose(heading, prose, token.level, line, check, quoted)

    def _add_preamble_prose(
        self, prose: str, line: int, check: ListCheck | None
    ) -> None:
        pending = self.references.get(self.current)
        if check is not None and pending is not None and check.item().match(pending):
            return
        reference = (
            self.forward_reference(prose, line) if check is None else check.following
        )
        if reference is not None:
            if self.preamble_line is None:
                self.preamble_line = line
            self.add_reference(self.current, reference)

    def _add_heading_prose(
        self,
        heading: Heading,
        prose: str,
        level: int,
        line: int,
        check: ListCheck | None,
        quoted: bool,
    ) -> None:
        if not quoted:
            self.record_restriction_prose(prose)
            if (
                self.numbered_scopes[-1][1]
                and level == 1
                and shared_scope_kind(prose) == "independent"
            ):
                self.numbered_scopes[-1] = (heading.level, False)
        instruction = check is None or (bool(heading.check_number) and check.imperative)
        if (
            not quoted
            and instruction
            and (
                check.substantive
                if check is not None
                else _heading_list_checks.has_instruction(prose)
            )
        ):
            self.mark_substantive()
        if (
            check is not None
            and not instruction
            and self._consume_or_record_check(heading, check)
        ):
            return
        reference = (
            check.following
            if check is not None
            else self.forward_reference(prose, line)
        )
        self._route_prose_reference(heading, reference)

    def _consume_or_record_check(self, heading: Heading, check: ListCheck) -> bool:
        item = check.item()
        pending = self.references.get(self.current)
        if pending is not None:
            return item.match(pending)
        if self.steps and self.current == self.steps[-1]:
            return False
        self.check_items.setdefault(self.current, []).append(item)
        if check.imperative and check.following and not heading.check_number:
            self.list_prerequisites.setdefault(self.current, CheckReference()).extend(
                check.following
            )
        return True

    def _route_prose_reference(
        self, heading: Heading, reference: CheckReference | None
    ) -> None:
        if self.steps:
            self.add_reference(self.steps[-1], reference)
        elif heading.check_number is None:
            self.add_reference(self.current, reference)
        elif reference is not None:
            if previous := self.heading_prerequisites.get(self.current):
                previous.extend(reference)
            else:
                self.heading_prerequisites[self.current] = reference

    def open_lesson(self, previous_end: int) -> _ProcedureHeadings:
        start = self.current
        heading = self.headings.get(start)
        if (
            heading is None
            or heading.end < previous_end
            or self.excluded_level is not None
        ):
            return _ProcedureHeadings(self.count_origins)
        managed = _ProcedureHeadings(
            self.count_origins,
            headings={start: heading},
            numbered_scopes=[(heading.level, heading.introduces_numbered_steps)],
            steps=[start],
            platform_headings=[start] if heading.is_platform else [],
            current=start,
        )
        managed.add_reference(start, self.references.pop(start, None))
        managed.add_reference(start, self.heading_prerequisites.pop(start, None))
        return managed

    def classify(self, end: int) -> HeadingTree:
        tree = classify_headings(
            self.headings,
            end,
            self.references,
            self.platform_sections,
            self.check_items,
            self.substantive,
            self.heading_prerequisites,
            self.list_prerequisites,
            self.restriction_prose,
        )
        if self.preamble_line is not None and -1 in tree.required_ends:
            tree.required_ends[self.preamble_line] = tree.required_ends.pop(-1)
        return tree


def _apply_procedure_token(
    source: _ProcedureHeadings,
    blocks: list[Token],
    index: int,
    bounds: tuple[int, int],
    checks: dict[int, ListCheck],
    handled_prose: set[int],
    quoted: bool,
) -> None:
    token = blocks[index]
    first, last = bounds
    if token.type == "heading_open":
        source.add_heading(first, last, int(token.tag[1:]), blocks[index + 1])
    elif token.type == "inline" and blocks[index - 1].type != "heading_open":
        if index not in handled_prose:
            source.add_prose(token, first, checks.get(index), quoted)
    elif (
        token.type in {"fence", "code_block"}
        and source.excluded_level is None
        and token.content.strip()
    ):
        source.mark_substantive()
    elif (
        token.type == "html_block"
        and source.excluded_level is None
        and token.content.lstrip().startswith("<!--")
    ):
        source.record_restriction_prose(token.content)


def procedure_tree(
    blocks: list[Token],
    lines: list[str],
    lesson_spans: list[tuple[int, int]],
    navigation: tuple[int, int] | None,
) -> tuple[dict[int, Heading], HeadingTree, list[tuple[int, int | None]]]:
    """Classify authored headings and collect required spans from all lesson scopes.

    The heading map and tree describe authored content. The required spans also
    include managed lessons, in stable order by zero-based source start line.
    A span ends at its exclusive source line, or at None if unresolved.
    """
    count_origins: dict[int, int] = {}
    checks, handled_prose = _heading_list_checks.collect_list_checks(
        blocks, count_origins
    )
    authored = _ProcedureHeadings(count_origins)
    spans = iter(lesson_spans)
    lesson = next(spans, None)
    managed = _ProcedureHeadings(count_origins)
    required: list[tuple[int, int | None]] = []
    evidence = verified_evidence_spans(blocks, lines, lesson_spans)
    span = next(evidence, None)
    previous_lesson_end = -1
    quote_depth = 0
    for index, token in enumerate(blocks):
        if token.type == "blockquote_open":
            quote_depth += 1
        elif token.type == "blockquote_close":
            quote_depth -= 1
        if token.map is None or (token.type != "inline" and token.level != 0):
            continue
        first, last = token.map
        if navigation is not None and navigation[0] <= first < navigation[1]:
            continue
        if lesson is not None and first >= lesson[1]:
            previous_lesson_end = lesson[1]
            required.extend(managed.classify(previous_lesson_end).required_ends.items())
            managed = _ProcedureHeadings(count_origins)
            lesson = next(spans, None)
        source = authored
        if lesson is not None and lesson[0] <= first < lesson[1]:
            if first == lesson[0]:
                managed = authored.open_lesson(previous_lesson_end)
            while span is not None and first >= span[1]:
                span = next(evidence, None)
            if span is not None and span[0] <= first < span[1]:
                continue
            source = managed
        _apply_procedure_token(
            source,
            blocks,
            index,
            (first, last),
            checks,
            handled_prose,
            bool(quote_depth),
        )
    if lesson is not None:
        required.extend(managed.classify(lesson[1]).required_ends.items())
    tree = authored.classify(len(lines))
    required.extend(tree.required_ends.items())
    required.sort(key=lambda entry: entry[0])
    return authored.headings, tree, required

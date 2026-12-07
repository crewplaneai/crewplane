"""Collect procedure headings and list instructions from CommonMark tokens."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from markdown_it.token import Token

from .check_matching import CheckItem, CheckReference
from .check_requests import (
    FORWARD_REFERENCE,
    counted_request_scope,
    following_check_reference,
)
from .generated_evidence import verified_evidence_spans
from .heading_tree import CHECK_HEADING, Heading, HeadingTree, classify_headings
from .section_scope import shared_scope_kind

_RESTRICTION_DIRECTION = re.compile(r"\b(?:above|below)\b", re.IGNORECASE)
_EXAMPLE_QUOTE = re.compile(
    r"^(?:(?:retired|obsolete|superseded)\s+)?examples?\b", re.IGNORECASE
)


def visible_heading(inline: Token) -> str:
    parts = []
    for child in inline.children or ():
        if child.type in {"text", "code_inline"}:
            parts.append(child.content)
        elif child.type in {"softbreak", "hardbreak"} or (
            child.type == "html_inline"
            and re.match(r"<br(?=[\s/>])", child.content, re.IGNORECASE)
        ):
            parts.append(" ")
    return "".join(parts)


@dataclass
class _ListCheck:
    line: int
    number: str
    following: CheckReference | None = None
    substantive: bool = False
    imperative: bool = False
    list_introduction: int | None = None
    list_request: tuple[int, bool] | None = None

    def add_prose(self, prose: str, line: int, quoted: bool = False) -> None:
        self.substantive |= not quoted and _has_instruction(prose)
        if reference := following_check_reference(prose, line):
            if reference.counts or reference.numbers:
                self.list_request = (line, bool(reference.counts))
            if self.following is None:
                self.following = reference
            else:
                self.following.extend(reference)

    def item(self) -> CheckItem:
        return CheckItem(
            self.line,
            self.number,
            self.following,
            self.substantive,
            self.list_introduction,
            self.imperative,
        )


def _has_instruction(prose: str) -> bool:
    return any(character.isalnum() for character in prose)


def _list_introduction(
    blocks: list[Token], index: int, count_origins: dict[int, int]
) -> tuple[int | None, bool]:
    close = index - 1
    if close < 1 or blocks[close].type not in {"paragraph_close", "heading_close"}:
        return None, False
    inline = blocks[close - 1]
    if inline.map is None:
        return None, False
    line = inline.map[0]
    prose = visible_heading(inline)
    reference = following_check_reference(prose, line)
    if reference is None or not (reference.counts or reference.numbers):
        return None, False
    scope = counted_request_scope(prose) if reference.counts else None
    if scope is not None and blocks[index].type == "ordered_list_open":
        close -= 3
        while (
            close >= 1
            and blocks[close].type == "paragraph_close"
            and blocks[close].level == blocks[index].level
        ):
            inline = blocks[close - 1]
            if inline.map is None:
                break
            earlier = inline.map[0]
            previous_prose = visible_heading(inline)
            previous = following_check_reference(previous_prose, earlier)
            earlier_scope = counted_request_scope(previous_prose)
            if (
                previous is None
                or earlier_scope is None
                or previous.counts.get(earlier) != reference.counts[line]
                or previous.numbers.keys() != reference.numbers.keys()
                or previous.platform != reference.platform
                or not scope.agrees_with(earlier_scope)
            ):
                break
            count_origins[earlier] = line
            if scope.refers_back:
                scope = earlier_scope
            close -= 3
    return line, bool(reference.counts)


def _list_checks(
    blocks: list[Token], count_origins: dict[int, int]
) -> tuple[dict[int, _ListCheck], set[int]]:
    checks: dict[int, _ListCheck] = {}
    handled_prose: set[int] = set()
    items: list[_ListCheck | None] = []
    example_quotes: list[bool] = []
    list_requests: list[tuple[int | None, bool]] = []
    for index, token in enumerate(blocks):
        match token.type:
            case "blockquote_open":
                example_quotes.append(
                    bool(example_quotes and example_quotes[-1])
                    or (
                        blocks[index + 1].type in {"paragraph_open", "heading_open"}
                        and bool(
                            _EXAMPLE_QUOTE.match(
                                visible_heading(blocks[index + 2]).lstrip()
                            )
                        )
                    )
                )
            case "blockquote_close":
                example_quotes.pop()
            case "bullet_list_open" | "ordered_list_open":
                introduction, counted = (
                    (None, False)
                    if example_quotes
                    else _list_introduction(blocks, index, count_origins)
                )
                if items and not example_quotes:
                    owner = items[-1]
                    if introduction is None and owner and owner.list_request:
                        introduction, counted = owner.list_request
                    if owner:
                        owner.list_request = None
                    if introduction is None and token.map:
                        # An unbound nested item can satisfy a name without spending
                        # a count from a surrounding list.
                        introduction = token.map[0]
                list_requests.append(
                    (introduction, counted and token.type == "ordered_list_open")
                )
            case "bullet_list_close" | "ordered_list_close":
                list_requests.pop()
            case "list_item_open":
                items.append(None)
            case "list_item_close":
                items.pop()
            case "inline" if example_quotes and example_quotes[-1]:
                handled_prose.add(index)
            case "inline" if (
                items and token.map and blocks[index - 1].type == "paragraph_open"
            ):
                line = token.map[0]
                if not example_quotes and blocks[index - 2].type == "list_item_open":
                    prose = visible_heading(token).lstrip()
                    item = _labeled_check(prose, line)
                    introduction, counted = list_requests[-1]
                    if item is None and counted:
                        item = _ListCheck(line, "")
                        item.add_prose(prose, line)
                    if item is not None:
                        # A labeled peer may continue a request from the previous item.
                        if not item.number or len(list_requests) > 1:
                            item.list_introduction = introduction
                        items[-1] = checks[index] = item
                        continue
                if item := next(
                    (check for check in reversed(items) if check is not None), None
                ):
                    item.add_prose(visible_heading(token), line, bool(example_quotes))
                    handled_prose.add(index)
            case "fence" | "code_block" if items and not example_quotes:
                if item := next(
                    (check for check in reversed(items) if check is not None), None
                ):
                    item.substantive |= bool(token.content.strip())
    for check in checks.values():
        if check.following is not None:
            check.following.coalesce_counts(count_origins)
    return checks, handled_prose


def _labeled_check(prose: str, line: int) -> _ListCheck | None:
    label = CHECK_HEADING.match(prose)
    if label is None:
        return None
    instruction = prose[label.end() :].lstrip()
    if FORWARD_REFERENCE.match(instruction):
        return None
    check = _ListCheck(
        line,
        label[1] or "",
        imperative=(
            label[0].casefold() == "check"
            and bool(instruction)
            and not instruction.startswith((":", "-", "–", "—"))
        ),
    )
    check.add_prose(instruction, line)
    return check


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
        self, token: Token, line: int, check: _ListCheck | None, quoted: bool
    ) -> None:
        if self.excluded_level is not None:
            return
        prose = visible_heading(token)
        heading = self.headings.get(self.current)
        if heading is None:
            pending = self.references.get(self.current)
            if (
                check is not None
                and pending is not None
                and check.item().match(pending)
            ):
                return
            reference = (
                self.forward_reference(prose, line)
                if check is None
                else check.following
            )
            if reference is not None:
                if self.preamble_line is None:
                    self.preamble_line = line
                self.add_reference(self.current, reference)
            return
        if not quoted:
            self.record_restriction_prose(prose)
            if (
                self.numbered_scopes[-1][1]
                and token.level == 1
                and shared_scope_kind(prose) == "independent"
            ):
                self.numbered_scopes[-1] = (heading.level, False)
        instruction = check is None or (bool(heading.check_number) and check.imperative)
        if (
            not quoted
            and instruction
            and (check.substantive if check is not None else _has_instruction(prose))
        ):
            self.mark_substantive()
        if check is not None and not instruction:
            item = check.item()
            reference = self.references.get(self.current)
            if reference is not None and item.match(reference):
                return
            if reference is None and (not self.steps or self.current != self.steps[-1]):
                self.check_items.setdefault(self.current, []).append(item)
                if check.imperative and check.following and not heading.check_number:
                    self.list_prerequisites.setdefault(
                        self.current, CheckReference()
                    ).extend(check.following)
                return
        reference = (
            check.following
            if check is not None
            else self.forward_reference(prose, line)
        )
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


def procedure_tree(
    blocks: list[Token],
    lines: list[str],
    lesson_spans: list[tuple[int, int]],
    navigation: tuple[int, int] | None,
) -> tuple[dict[int, Heading], HeadingTree, list[tuple[int, int | None]]]:
    count_origins: dict[int, int] = {}
    checks, handled_prose = _list_checks(blocks, count_origins)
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
        if token.type == "heading_open":
            source.add_heading(first, last, int(token.tag[1:]), blocks[index + 1])
        elif token.type == "inline" and blocks[index - 1].type != "heading_open":
            if index not in handled_prose:
                source.add_prose(token, first, checks.get(index), bool(quote_depth))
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
    if lesson is not None:
        required.extend(managed.classify(lesson[1]).required_ends.items())
    tree = authored.classify(len(lines))
    required.extend(tree.required_ends.items())
    required.sort(key=lambda entry: entry[0])
    return authored.headings, tree, required

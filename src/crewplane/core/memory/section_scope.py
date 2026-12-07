"""Assemble inherited heading scope without duplicating authored content."""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from heapq import heappop, heappush
from itertools import groupby
from typing import TYPE_CHECKING, Literal

from markdown_it.token import Token

from .generated_evidence import LESSON_END, LESSON_START
from .markdown import markdown_lines, parse_markdown
from .project import MEMORY_TITLE

if TYPE_CHECKING:
    from .heading_tree import HeadingTree

_PLATFORM_NAMES = re.compile(r"\b(?:linux|macos|windows|freebsd|wsl2?)\b")
_SCOPE_WORD = r"(?!(?:and|or|but|then)\b)[\w/-]+"
_SCOPE_TARGET = rf"{_SCOPE_WORD}(?: {_SCOPE_WORD})*"
_NAMED_TARGET = rf"(?!(?:require|restart|retry|run|use)\b){_SCOPE_WORD}"
# Bare names can share a resource noun. Keep coordinated instructions with their siblings.
_SHARED_SCOPE = re.compile(
    rf"(?:applies|these procedures apply) (?:only )?to (?:"
    rf"the {_SCOPE_WORD} (?:and|or) {_NAMED_TARGET} [\w/-]+s"
    rf"|{_SCOPE_TARGET}(?: (?:and|or) (?:to {_SCOPE_TARGET}|the {_NAMED_TARGET}(?: {_SCOPE_WORD})?|{_NAMED_TARGET}))*)"
)
_INDEPENDENT_PROCEDURES = re.compile(
    r"each (?:entry|procedure)(?: below)? is (?:independent|an independent (?:operating )?procedure)"
    r"|(?:these|the following) (?:entries|procedures) are independent"
    r"|the tasks below are independent"
)

_NEGATED_APPLY = r"(?:do(?:es)? not|do(?:es)?n['’]t|never)\s+apply\b"
_ASSIGNMENT_CLAUSE = re.compile(
    rf"[.!?;,](?=\s|$)|\bbut\b|\band\s+(?=apply\b|{_NEGATED_APPLY})"
)
_EXCLUDE_ASSIGNMENT = re.compile(rf"\b{_NEGATED_APPLY}")

NAV_START = "<!-- crewplane:topics -->"
NAV_END = "<!-- /crewplane:topics -->"


def without_project_title(text: str) -> str:
    if text == f"# {MEMORY_TITLE}":
        return ""
    if not text.lstrip(" #\t").startswith(MEMORY_TITLE):
        return text
    lines = markdown_lines(text)
    blocks = parse_markdown("".join(lines[:2]))
    heading = blocks[0]
    if heading.tag == "h1" and heading.map and blocks[1].content == MEMORY_TITLE:
        return "".join(lines[heading.map[1] :])
    return text


def is_shared_scope_intro(lines: list[str]) -> bool:
    """Every introductory paragraph must apply to the independent procedures."""
    paragraphs = [
        "".join(group)
        for has_text, group in groupby(
            lines, key=lambda line: bool(line.strip(" \t\r\n"))
        )
        if has_text
    ]
    return bool(paragraphs) and all(shared_scope_kind(p) for p in paragraphs)


def shared_scope_kind(paragraph: str) -> Literal["independent", "scope"] | None:
    text = " ".join(paragraph.rstrip().casefold().removesuffix(".").splitlines())
    if _INDEPENDENT_PROCEDURES.fullmatch(text):
        return "independent"
    platform = text.removeprefix("only on ").removesuffix(" only")
    if _PLATFORM_NAMES.fullmatch(platform) or _SHARED_SCOPE.fullmatch(text):
        return "scope"
    return None


def lesson_spans(blocks: list[Token]) -> Iterator[tuple[int, int]]:
    starts: int | None = None
    for token in blocks:
        if token.type != "html_block" or token.level != 0 or token.map is None:
            continue
        marker = token.content.strip()
        if marker == LESSON_START and starts is None:
            starts = token.map[0]
        elif marker == LESSON_END and starts is not None:
            yield starts, token.map[1]
            starts = None
        elif marker in {LESSON_START, LESSON_END}:
            raise ValueError("Managed lesson markers are ambiguous.")
    if starts is not None:
        raise ValueError("Managed lesson markers are incomplete.")


def navigation_span(blocks: list[Token]) -> tuple[int, int] | None:
    """Return the line range of the managed top-level HTML comment pair."""
    markers = [
        (token.content.strip(), token.map)
        for token in blocks
        if token.type == "html_block"
        and token.level == 0
        and token.map is not None
        and token.content.strip() in {NAV_START, NAV_END}
    ]
    if not markers:
        return None
    if [marker for marker, _ in markers] != [NAV_START, NAV_END]:
        raise ValueError("Managed navigation markers are ambiguous.")
    return markers[0][1][0], markers[1][1][1]


@dataclass(frozen=True)
class HeadingScope:
    level: int
    title: str
    start: int
    text: str
    size: int
    labels: frozenset[str]
    definitions: frozenset[str]
    spans: tuple[tuple[int, int], ...]


class QualificationCoverage:
    """Track delivered lines and follow the exceptions of copied steps."""

    def __init__(
        self,
        copied_spans: list[tuple[int, int]],
        step_lines: list[int],
        step_qualifications: dict[int, tuple[int, ...]],
    ):
        self.step_lines = step_lines
        self.step_qualifications = step_qualifications
        self.spans = joined_spans(copied_spans)
        self.added: list[tuple[int, int]] = []
        self.queued: set[int] = set()
        self.pending: list[int] = []
        for first, last in self.spans:
            self.follow_steps(first, last)

    def require(self, qualifications: tuple[int, ...]) -> None:
        for qualification in qualifications:
            if qualification not in self.queued:
                heappush(self.pending, qualification)
                self.queued.add(qualification)

    def follow_steps(self, first: int, last: int) -> None:
        start = bisect_left(self.step_lines, first)
        end = bisect_left(self.step_lines, last, lo=start)
        for step in self.step_lines[start:end]:
            self.require(self.step_qualifications[step])

    def covers(self, first: int, last: int) -> bool:
        index = bisect_right(self.spans, first, key=lambda span: span[0]) - 1
        return index >= 0 and last <= self.spans[index][1]

    def copy(self, first: int, last: int) -> None:
        gaps = list(uncovered_spans([(first, last)], self.spans))
        if not gaps:
            return
        self.added.extend(gaps)
        for start, end in gaps:
            self.follow_steps(start, end)
        left = bisect_left(self.spans, first, key=lambda span: span[1])
        right = bisect_right(self.spans, last, lo=left, key=lambda span: span[0])
        if left < right:
            first = min(first, self.spans[left][0])
            last = max(last, self.spans[right - 1][1])
        self.spans[left:right] = [(first, last)]

    def next(self) -> int | None:
        return heappop(self.pending) if self.pending else None


def branch_spans(
    span: tuple[int, int],
    tree: HeadingTree,
    excluded: set[int],
    qualification_steps: dict[int, list[int]],
    step_run: int | None,
) -> Iterator[tuple[int, int]]:
    first, last = span
    for line in range(first, last):
        if line < first:
            continue
        if step_run is None or line not in tree.auxiliary:
            if line not in excluded:
                continue
            owners = qualification_steps.get(line)
            if step_run is not None and owners:
                position = bisect_left(owners, step_run)
                if position < len(owners) and owners[position] < last:
                    continue
        if first < line:
            yield first, line
        first = tree.ends[line]
    if first < last:
        yield first, last


def joined_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    joined: list[tuple[int, int]] = []
    for first, last in sorted(spans):
        if joined and first <= joined[-1][1]:
            joined[-1] = (joined[-1][0], max(joined[-1][1], last))
        else:
            joined.append((first, last))
    return joined


def covers_check_scopes(
    copied: list[tuple[int, int]],
    inherited: list[HeadingScope],
    required_ends: list[tuple[int, int | None]],
) -> bool:
    """A missing check excludes its request. An ambiguous list needs its enclosing text."""
    if not required_ends:
        return True
    spans = [*copied, *(span for scope in inherited for span in scope.spans)]
    for first, last in joined_spans(spans):
        position = bisect_left(required_ends, first, key=lambda entry: entry[0])
        while position < len(required_ends):
            line, required_end = required_ends[position]
            if line >= last:
                break
            if required_end is None or required_end > last:
                return False
            position += 1
    return True


def uncovered_spans(
    spans: Sequence[tuple[int, int]], covered: list[tuple[int, int]]
) -> Iterator[tuple[int, int]]:
    for first, last in spans:
        index = bisect_right(covered, first, key=lambda span: span[1])
        while index < len(covered) and covered[index][0] < last:
            start, end = covered[index]
            if first < start:
                yield first, start
            first = max(first, end)
            index += 1
        if first < last:
            yield first, last


def _clip_spans(
    spans: list[tuple[int, int]], first: int, last: int
) -> list[tuple[int, int]]:
    index = bisect_right(spans, first, key=lambda span: span[1])
    clipped = []
    while index < len(spans) and spans[index][0] < last:
        start, end = spans[index]
        clipped.append((max(first, start), min(last, end)))
        index += 1
    return clipped


def place_shared_checks(
    preamble: HeadingScope,
    body: list[tuple[int, int]],
    members: list[tuple[int, int]],
) -> list[tuple[int, int]]:
    """Keep a partially shared request in order, even across disjoint check spans."""
    preamble_spans = joined_spans(list(preamble.spans))
    body_spans = joined_spans(body)
    inherited = [
        span
        for first, last in members
        for span in _clip_spans(preamble_spans, first, last)
    ]
    local = [
        span for first, last in members for span in _clip_spans(body_spans, first, last)
    ]
    missing = list(uncovered_spans(inherited, local))
    if not missing or missing == inherited:
        return body

    result = []
    pending = iter(missing)
    next_span = next(pending, None)
    for first, last in body:
        while next_span is not None and next_span[0] < first:
            result.append(next_span)
            next_span = next(pending, None)
        result.append((first, last))
    if next_span is not None:
        result.append(next_span)
        result.extend(pending)
    return result


def render_scope_spans(
    spans: Sequence[tuple[int, int]], source_lines: list[str]
) -> str:
    return "\n\n".join(
        "".join(source_lines[first:last]).rstrip("\r\n") for first, last in spans
    )


def deduplicate_preamble(
    scope: list[HeadingScope],
    copied_spans: list[tuple[int, int]],
    check_groups: list[tuple[int, int]],
    source_lines: list[str],
    labels_by_line: dict[int, set[str]],
    definitions_by_line: dict[int, set[str]],
) -> None:
    def use_spans(
        heading: HeadingScope, spans: tuple[tuple[int, int], ...]
    ) -> HeadingScope:
        if spans == heading.spans:
            return heading
        text = render_scope_spans(spans, source_lines)
        return replace(
            heading,
            text=text,
            size=len(text.encode()),
            labels=contained_labels(spans, labels_by_line)
            if heading.labels
            else frozenset(),
            definitions=contained_labels(spans, definitions_by_line)
            if heading.definitions
            else frozenset(),
            spans=spans,
        )

    for index, preamble in enumerate(scope):
        if preamble.level or preamble.start:
            continue
        if len(scope) > 1:
            remaining = joined_spans(
                list(uncovered_spans(preamble.spans, joined_spans(copied_spans)))
            )
            retained_checks = [
                span
                for first, last in check_groups
                for span in _clip_spans(remaining, first, last)
            ]
            for position, heading in enumerate(scope):
                if position != index:
                    scope[position] = use_spans(
                        heading, tuple(uncovered_spans(heading.spans, retained_checks))
                    )
        covered = joined_spans(
            [
                *copied_spans,
                *(span for s in scope if s is not preamble for span in s.spans),
            ]
        )
        spans = tuple(uncovered_spans(preamble.spans, covered))
        scope[index] = use_spans(preamble, spans)
        scope[:] = [heading for heading in scope if heading.text]
        return


def contained_labels(
    spans: Sequence[tuple[int, int]], labels_by_line: dict[int, set[str]]
) -> frozenset[str]:
    return frozenset(
        label
        for first, last in spans
        for line in range(first, last)
        for label in labels_by_line.get(line, ())
    )


def restriction_scope(
    span: tuple[int, int],
    navigation: tuple[int, int] | None,
    source_lines: list[str],
    labels_by_line: dict[int, set[str]],
    definitions_by_line: dict[int, set[str]],
) -> HeadingScope:
    spans = (
        (span,) if navigation is None else tuple(uncovered_spans([span], [navigation]))
    )
    text = "".join("".join(source_lines[first:last]) for first, last in spans).rstrip(
        "\r\n"
    )
    return HeadingScope(
        0,
        "",
        span[0],
        text,
        len(text.encode()),
        contained_labels(spans, labels_by_line),
        contained_labels(spans, definitions_by_line),
        spans,
    )


def inherited_scope(
    document_scope: list[tuple[HeadingScope, int]],
    parents: list[HeadingScope],
    copied_spans: list[tuple[int, int]],
    restrictions: dict[int, list[tuple[HeadingScope, int]]],
    heading: int,
) -> list[HeadingScope]:
    if restrictions:
        scoped = [
            entry
            for parent in parents
            if parent.level
            for entry in restrictions.get(parent.start, ())
        ]
        scoped.extend(restrictions.get(heading, ()))
        if scoped:
            document_scope = sorted(
                [*document_scope, *scoped], key=lambda entry: entry[0].start
            )
    if not document_scope:
        return [parent for parent in parents if parent.text]
    spans = iter(joined_spans([*copied_spans, *(s for p in parents for s in p.spans)]))
    span = next(spans, None)
    parents_by_start = {parent.start: parent for parent in parents if parent.text}
    shared = {}
    for introduction, end in document_scope:
        parent = parents_by_start.get(introduction.start)
        if parent and parent.text.startswith(introduction.text):
            shared[parent.start] = parent
            continue
        while span is not None and span[1] <= introduction.start:
            span = next(spans, None)
        if span is None or not (span[0] <= introduction.start and end <= span[1]):
            shared[introduction.start] = introduction
    local = [
        parent
        for parent in parents_by_start.values()
        if (prefix := shared.get(parent.start)) is None
        or not prefix.text.startswith(parent.text)
    ]
    return [*shared.values(), *local]


def independent_branches(
    children: list[int], shared: tuple[int, ...], step_ends: dict[int, int]
) -> int:
    qualified = set(shared)
    count, end = 0, -1
    for child in children:
        if child >= end and child not in qualified:
            count += 1
            end = step_ends.get(child, child)
    return count


def platform_restriction_owners(
    restriction: str,
    prose_by_level: dict[int, list[str]],
    previous: tuple[int, str] | None,
    following: tuple[int, str] | None,
) -> tuple[int, ...] | None:
    targets = [
        (
            index,
            re.compile(rf"(?<!\w){re.escape(' '.join(title.split()))}\s+{direction}\b"),
        )
        for neighbor, direction in ((previous, "above"), (following, "below"))
        if neighbor is not None
        for index, title in (neighbor,)
    ]
    assigned: set[int] = set()
    excluded: set[int] = set()
    for level in sorted(prose_by_level):
        at_level: set[int] = set()
        for paragraph in prose_by_level[level]:
            for clause in _ASSIGNMENT_CLAUSE.split(paragraph):
                mentions = (index for index, target in targets if target.search(clause))
                if _EXCLUDE_ASSIGNMENT.search(clause):
                    excluded.update(mentions)
                else:
                    at_level.update(mentions)
        if not assigned:
            assigned = at_level
    if assigned & excluded:
        return None
    if assigned:
        return tuple(sorted(assigned))

    restriction_platforms = {
        name.removesuffix("2") for name in _PLATFORM_NAMES.findall(restriction)
    }
    for neighbor in (previous, following):
        if neighbor is None or neighbor[0] in excluded:
            continue
        index, title = neighbor
        platforms = {name.removesuffix("2") for name in _PLATFORM_NAMES.findall(title)}
        if (
            not restriction_platforms
            or not platforms
            or restriction_platforms & platforms
        ):
            return (index,)
    return ()

"""Classify scope and platform language for within-lesson check validation."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Literal

from markdown_it.token import Token

from .generated_evidence import LESSON_END, LESSON_START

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


def joined_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    joined: list[tuple[int, int]] = []
    for first, last in sorted(spans):
        if joined and first <= joined[-1][1]:
            joined[-1] = (joined[-1][0], max(joined[-1][1], last))
        else:
            joined.append((first, last))
    return joined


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

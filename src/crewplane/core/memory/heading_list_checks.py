"""Resolve check ownership and count introductions across CommonMark lists."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .check_matching import CheckItem
from .check_requests import (
    FORWARD_REFERENCE,
    counted_request_scope,
    following_check_reference,
)
from .heading_tree import CHECK_HEADING

if TYPE_CHECKING:
    from markdown_it.token import Token

    from .check_matching import CheckReference
    from .check_requests import CountedScope

_EXAMPLE_QUOTE = re.compile(
    r"^(?:(?:retired|obsolete|superseded)\s+)?examples?\b", re.IGNORECASE
)


def visible_heading(inline: Token) -> str:
    """Join inline text and code, mapping Markdown breaks and HTML br to spaces."""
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


def has_instruction(prose: str) -> bool:
    return any(character.isalnum() for character in prose)


@dataclass
class ListCheck:
    line: int
    number: str
    following: CheckReference | None = None
    substantive: bool = False
    imperative: bool = False
    list_introduction: int | None = None
    list_request: tuple[int, bool] | None = None

    def add_prose(self, prose: str, line: int, quoted: bool = False) -> None:
        self.substantive |= not quoted and has_instruction(prose)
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


def _record_earlier_count_origins(
    blocks: list[Token],
    index: int,
    line: int,
    reference: CheckReference,
    scope: CountedScope,
    count_origins: dict[int, int],
) -> None:
    close = index - 4  # The paragraph before the immediate introduction.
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
        _record_earlier_count_origins(
            blocks, index, line, reference, scope, count_origins
        )
    return line, bool(reference.counts)


def _labeled_check(prose: str, line: int) -> ListCheck | None:
    label = CHECK_HEADING.match(prose)
    if label is None:
        return None
    instruction = prose[label.end() :].lstrip()
    if FORWARD_REFERENCE.match(instruction):
        return None
    check = ListCheck(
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
class _ListScan:
    blocks: list[Token]
    count_origins: dict[int, int]
    checks: dict[int, ListCheck] = field(default_factory=dict)
    handled_prose: set[int] = field(default_factory=set)
    items: list[ListCheck | None] = field(default_factory=list)
    example_quotes: list[bool] = field(default_factory=list)
    list_requests: list[tuple[int | None, bool]] = field(default_factory=list)

    def open_quote(self, index: int) -> None:
        self.example_quotes.append(
            bool(self.example_quotes and self.example_quotes[-1])
            or (
                self.blocks[index + 1].type in {"paragraph_open", "heading_open"}
                and bool(
                    _EXAMPLE_QUOTE.match(
                        visible_heading(self.blocks[index + 2]).lstrip()
                    )
                )
            )
        )

    def open_list(self, index: int) -> None:
        token = self.blocks[index]
        introduction, counted = (
            (None, False)
            if self.example_quotes
            else _list_introduction(self.blocks, index, self.count_origins)
        )
        if self.items and not self.example_quotes:
            introduction, counted = self._take_nested_request(
                token, introduction, counted
            )
        self.list_requests.append(
            (introduction, counted and token.type == "ordered_list_open")
        )

    def _take_nested_request(
        self, token: Token, introduction: int | None, counted: bool
    ) -> tuple[int | None, bool]:
        owner = self.items[-1]
        if owner is not None:
            if introduction is None and owner.list_request:
                introduction, counted = owner.list_request
            owner.list_request = None
        if introduction is None and token.map:
            # Name matching does not spend a count from a surrounding list.
            introduction = token.map[0]
        return introduction, counted

    def enclosing_check(self) -> ListCheck | None:
        return next(
            (check for check in reversed(self.items) if check is not None), None
        )

    def add_inline(self, index: int) -> None:
        if self.example_quotes and self.example_quotes[-1]:
            self.handled_prose.add(index)
            return
        token = self.blocks[index]
        if (
            not self.items
            or not token.map
            or self.blocks[index - 1].type != "paragraph_open"
        ):
            return
        line = token.map[0]
        if (
            not self.example_quotes
            and self.blocks[index - 2].type == "list_item_open"
            and self._record_new_check(index, token, line)
        ):
            return
        if item := self.enclosing_check():
            item.add_prose(visible_heading(token), line, bool(self.example_quotes))
            self.handled_prose.add(index)

    def _record_new_check(self, index: int, token: Token, line: int) -> bool:
        prose = visible_heading(token).lstrip()
        item = _labeled_check(prose, line)
        introduction, counted = self.list_requests[-1]
        if item is None and counted:
            item = ListCheck(line, "")
            item.add_prose(prose, line)
        if item is None:
            return False
        # A labeled peer may continue a request from the previous item.
        if not item.number or len(self.list_requests) > 1:
            item.list_introduction = introduction
        self.items[-1] = self.checks[index] = item
        return True


def collect_list_checks(
    blocks: list[Token], count_origins: dict[int, int]
) -> tuple[dict[int, ListCheck], set[int]]:
    """Index list checks and consumed inline tokens, recording count origins."""
    scan = _ListScan(blocks, count_origins)
    for index, token in enumerate(blocks):
        match token.type:
            case "blockquote_open":
                scan.open_quote(index)
            case "blockquote_close":
                scan.example_quotes.pop()
            case "bullet_list_open" | "ordered_list_open":
                scan.open_list(index)
            case "bullet_list_close" | "ordered_list_close":
                scan.list_requests.pop()
            case "list_item_open":
                scan.items.append(None)
            case "list_item_close":
                scan.items.pop()
            case "inline":
                scan.add_inline(index)
            case "fence" | "code_block" if scan.items and not scan.example_quotes:
                if item := scan.enclosing_check():
                    item.substantive |= bool(token.content.strip())
    for check in scan.checks.values():
        if check.following is not None:
            check.following.coalesce_counts(count_origins)
    return scan.checks, scan.handled_prose

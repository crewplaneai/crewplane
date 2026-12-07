"""Match check items against named, counted, and open-ended requests."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class CheckReference:
    numbers: dict[str, int] = field(default_factory=dict)
    counts: dict[int, int] = field(default_factory=dict)
    open_ended: bool = False
    matched_open: bool = False
    platform: bool = False
    definitions: dict[str, int] = field(default_factory=dict)
    open_after: int = -1
    ambiguous: bool = False
    empty_open_member: bool = False
    intact_scope_lines: set[int] = field(default_factory=set)

    @property
    def incomplete(self) -> bool:
        return bool(
            self.ambiguous
            or self.empty_open_member
            or self.numbers
            or self.counts
            or (self.open_ended and not self.matched_open)
        )

    def __bool__(self) -> bool:
        return bool(self.numbers or self.counts or self.open_ended)

    def extend(self, other: CheckReference, chained: bool = False) -> None:
        if not self and (not chained or other.counts):
            self.definitions.clear()
        awaiting_match = (self.open_ended and not self.matched_open) or (
            other.open_ended and not other.matched_open
        )
        for number, line in other.numbers.items():
            self.numbers[number] = max(self.numbers.get(number, -1), line)
        for start, count in other.counts.items():
            self.counts[start] = max(self.counts.get(start, 0), count)
        self.intact_scope_lines.update(other.intact_scope_lines)
        if other.open_ended:
            self.open_after = max(
                self.open_after if self.open_ended else -1, other.open_after
            )
        self.open_ended |= other.open_ended
        self.matched_open = not awaiting_match and (
            self.matched_open or other.matched_open
        )
        self.platform |= other.platform
        self.ambiguous |= other.ambiguous
        self.empty_open_member |= other.empty_open_member
        for number, line in other.definitions.items():
            previous = self.definitions.setdefault(number, line)
            self.ambiguous |= previous != line

    def coalesce_counts(self, origins: dict[int, int]) -> None:
        for line in tuple(self.counts):
            if (origin := origins.get(line)) is not None:
                self.counts[origin] = max(
                    self.counts.pop(line), self.counts.get(origin, 0)
                )

    def finish_open_sequence(self) -> None:
        if self.matched_open:
            self.open_ended = False

    def count_origin(self, line: int, introduction: int | None) -> int | None:
        if introduction is not None:
            return introduction if introduction in self.counts else None
        return next((start for start in reversed(self.counts) if start < line), None)

    def consume_count(self, start: int) -> None:
        if self.counts[start] == 1:
            del self.counts[start]
        else:
            self.counts[start] -= 1

    def accepts(
        self, number: str, line: int, named_only: bool, introduction: int | None = None
    ) -> bool:
        required_at = self.numbers.get(number)
        if required_at is not None and required_at < line:
            return True
        if named_only:
            return False
        if (previous := self.definitions.get(number)) is not None:
            return required_at is None and previous < line
        return bool(
            self.count_origin(line, introduction) is not None
            or (self.open_ended and self.open_after < line)
        )

    def match(
        self,
        number: str,
        line: int,
        named_only: bool = False,
        introduction: int | None = None,
    ) -> bool:
        if not self.accepts(number, line, named_only, introduction):
            return False
        required_at = self.numbers.get(number)
        named = required_at is not None and required_at < line
        previous = self.definitions.get(number)
        if not named and previous is not None:
            # Keep both live definitions in the rejected procedure's span.
            self.ambiguous = True
            return True
        eligible = not named_only or named
        open_check = eligible and self.open_ended and self.open_after < line
        if named:
            del self.numbers[number]
        if (
            eligible
            and previous is None
            and (start := self.count_origin(line, introduction)) is not None
        ):
            self.consume_count(start)
        self.matched_open |= open_check
        if number:
            self.definitions[number] = line
        return True


@dataclass(frozen=True)
class CheckItem:
    line: int
    number: str
    following: CheckReference | None
    substantive: bool
    list_introduction: int | None = None
    imperative: bool = False

    def accepts(self, reference: CheckReference, named_only: bool) -> bool:
        if not self.substantive:
            return False
        if self.list_introduction is not None and not self.number:
            return not named_only and self.list_introduction in reference.counts
        return reference.accepts(
            self.number, self.line, named_only, self.list_introduction
        )

    def match(self, reference: CheckReference, named_only: bool = False) -> bool:
        if not self.substantive:
            if (
                self.list_introduction is None
                and not named_only
                and reference.open_ended
                and reference.open_after < self.line
            ):
                reference.empty_open_member = True
            return False
        if self.list_introduction is not None and not self.number:
            if not self.accepts(reference, named_only):
                return False
            reference.consume_count(self.list_introduction)
        elif not reference.match(
            self.number, self.line, named_only, self.list_introduction
        ):
            return False
        if self.following is not None:
            reference.extend(self.following, chained=True)
        return True

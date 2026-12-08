"""Probe and consume check headings and their wrapper-owned prerequisites."""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from .check_matching import CheckItem

if TYPE_CHECKING:
    from .check_matching import CheckReference
    from .procedure_checks import CheckRun


@dataclass(frozen=True)
class _HeadingCheck:
    heading: int
    named_only: bool
    number: str | None
    siblings: list[int]
    items: list[CheckItem]
    has_children: bool
    substantive: bool
    prerequisite: CheckReference | None
    is_check_heading: bool


def _consume_items(
    items: list[CheckItem], reference: CheckReference, named_only: bool, owns_list: bool
) -> bool:
    matched = False
    for item in items:
        if item.match(reference, named_only):
            matched = True
        elif owns_list and not named_only and item.imperative and item.following:
            reference.extend(item.following, chained=True)
    return matched


@dataclass(frozen=True)
class CheckMatcher:
    """Read heading geometry and record consuming matches in the shared run results."""

    children: dict[int, list[int]]
    ends: dict[int, int]
    qualifications: set[int]
    independent: set[int]
    excluded: set[int]
    check_sections: dict[int, str]
    substantive_headings: set[int]
    platform_sections: set[int]
    check_items: dict[int, list[CheckItem]]
    auxiliary: set[int]
    check_heading_references: dict[int, CheckReference]
    failure_sections: set[int]
    deferred: dict[int, CheckReference]
    runs: dict[int, int]
    wrapper_owners: dict[int, dict[int, set[str]]]
    check_spans: dict[int, dict[int, int]]

    def record_span(self, owner: int, first: int, last: int) -> None:
        spans = self.check_spans.setdefault(owner, {})
        spans[first] = max(last, spans.get(first, first))

    def _describe(
        self,
        heading: int,
        candidates: list[int],
        reference: CheckReference,
        named_only: bool,
        standalone: bool = False,
    ) -> _HeadingCheck | None:
        named_only |= heading in self.independent and not reference.platform
        if (
            (not reference and not reference.definitions)
            or heading in self.excluded
            or (named_only and not reference.numbers)
        ):
            return None
        number = self.check_sections.get(heading)
        siblings = self.children.get(heading, [])
        items = self.check_items.get(heading, [])
        position = bisect_right(candidates, heading)
        has_children = (
            position < len(candidates) and candidates[position] < self.ends[heading]
        )
        substantive = heading in self.substantive_headings
        leaf_check = not items and not has_children and (substantive or not siblings)
        return _HeadingCheck(
            heading=heading,
            named_only=named_only,
            number=number,
            siblings=siblings,
            items=items,
            has_children=has_children,
            substantive=substantive,
            prerequisite=self.check_heading_references.get(heading),
            is_check_heading=not standalone
            and number is not None
            and (bool(number) or leaf_check),
        )

    def _breaks_open_sequence(self, child: int) -> bool:
        return (
            child not in self.qualifications
            and child not in self.check_sections
            and child not in self.auxiliary
        )

    def probe(
        self, heading: int, candidates: list[int], run: CheckRun, named_only: bool
    ) -> int | None:
        """Check eligibility without changing the live run or recording spans."""
        reference = run.reference
        check = self._describe(heading, candidates, reference, named_only)
        if check is None:
            return None
        if (
            (
                check.is_check_heading
                and check.substantive
                and reference.accepts(check.number or "", heading, check.named_only)
            )
            or (
                heading in self.platform_sections
                and reference.platform
                and reference.accepts("", heading, check.named_only)
            )
            or any(item.accepts(reference, check.named_only) for item in check.items)
        ):
            return self.ends[heading]
        if not check.has_children:
            return None
        for child in check.siblings:
            if self.probe(child, candidates, run, check.named_only) is not None:
                return self.ends[heading]
            if (
                run.reference.open_ended
                and run.reference.matched_open
                and self._breaks_open_sequence(child)
            ):
                run = replace(run, reference=replace(run.reference, open_ended=False))
        return None

    def consume(
        self,
        heading: int,
        candidates: list[int],
        run: CheckRun,
        named_only: bool = False,
        standalone: bool = False,
    ) -> int | None:
        """Apply a match in place and return the exclusive end when it contributes."""
        reference = run.reference
        check = self._describe(heading, candidates, reference, named_only, standalone)
        if check is None:
            return None
        has_prerequisites = check.prerequisite is not None or heading in self.deferred
        has_members = bool(check.items or check.has_children)
        if (
            not standalone
            and has_prerequisites
            and has_members
            and self.probe(heading, candidates, run, check.named_only) is None
        ):
            return None
        matched_heading = bool(
            check.is_check_heading
            and CheckItem(
                heading, check.number or "", check.prerequisite, check.substantive
            ).match(reference, check.named_only)
        )
        if has_members:
            return self._consume_wrapper(
                check, candidates, run, standalone, has_prerequisites, matched_heading
            )
        if matched_heading or (
            check.number is None
            and heading in self.platform_sections
            and reference.platform
            and reference.match("", heading, check.named_only)
        ):
            self.record_span(run.first, heading, self.ends[heading])
            return self.ends[heading]
        return None

    def _consume_wrapper(
        self,
        check: _HeadingCheck,
        candidates: list[int],
        run: CheckRun,
        standalone: bool,
        has_prerequisites: bool,
        matched_heading: bool,
    ) -> int | None:
        if not standalone and not matched_heading and check.prerequisite is not None:
            # A wrapper's title precedes its items and child headings.
            run.reference.extend(check.prerequisite, chained=True)
        matched_items = _consume_items(
            check.items,
            run.reference,
            check.named_only,
            standalone or has_prerequisites,
        )
        end: int | None = None
        if matched_heading:
            end = self.ends[check.heading]
        elif matched_items:
            end = check.siblings[0] if check.siblings else self.ends[check.heading]
        if check.has_children:
            end = self._consume_children(check, candidates, run, end, matched_heading)
        if end is None:
            return None
        return self._record_wrapper(check, run, end, matched_heading)

    def _consume_children(
        self,
        check: _HeadingCheck,
        candidates: list[int],
        run: CheckRun,
        end: int | None,
        matched_heading: bool,
    ) -> int | None:
        for child in check.siblings:
            if not run.reference and not run.reference.definitions:
                break
            matched = self.consume(child, candidates, run, check.named_only)
            if matched is not None:
                end = matched if end is None else max(end, matched)
            elif not matched_heading and self._breaks_open_sequence(child):
                run.reference.finish_open_sequence()
        return end

    def _record_wrapper(
        self, check: _HeadingCheck, run: CheckRun, end: int, matched_heading: bool
    ) -> int:
        # This remains the live set: later steps can extend the same run.
        self.wrapper_owners.setdefault(check.heading, {})[run.first] = run.step_numbers
        for child in check.siblings:
            if child in self.failure_sections:
                failure_end = max(self.ends[child], self.runs.get(child, 0))
                end = max(end, failure_end)
                self.record_span(run.first, child, self.ends[child])
        self.record_span(
            run.first,
            check.heading,
            self.ends[check.heading]
            if matched_heading or not check.siblings
            else check.siblings[0],
        )
        return end

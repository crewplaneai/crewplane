"""Resolve numbered, counted and consecutive checks into procedure spans."""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from . import markdown
from .check_matching import CheckReference
from .procedure_check_matching import CheckMatcher

if TYPE_CHECKING:
    from .check_matching import CheckItem

# Account for the queued interval and its entry in the per-owner span dictionary.
_CHECK_SPAN_BYTES = 128


@dataclass
class CheckRun:
    """A procedure's starting line, live request, and contributing steps."""

    first: int
    reference: CheckReference = field(default_factory=CheckReference)
    origins: set[int] = field(default_factory=set)
    step_numbers: set[str] = field(default_factory=set)

    def continue_from(self, other: CheckRun) -> None:
        """Merge the other run's request, origins, and step numbers in place."""
        self.reference.extend(other.reference)
        self.origins.update(other.origins)
        self.step_numbers.update(other.step_numbers)


@dataclass
class _SiblingScope:
    parent: int
    own_run: CheckRun | None
    own_candidates: list[int]
    candidates: list[int]
    enclosing_numbers: set[str]
    pending: CheckRun | None = None
    pending_started: bool = False
    trailing: bool = False
    preamble_check_end: int = -1


@dataclass
class _RunWalker:
    matcher: CheckMatcher
    steps: dict[int, str | None]
    check_references: dict[int, CheckReference]
    enclosing_steps: dict[int, int | None]
    named_exceptions: dict[int, str]
    checks_by_step: dict[int | None, list[int]]
    incomplete: set[int]
    carried: dict[int, CheckRun] = field(default_factory=dict)

    def walk_siblings(self, parent: int, siblings: list[int]) -> None:
        scope = self._open_scope(parent)
        for child in siblings:
            if child in self.matcher.auxiliary:
                continue
            own_match = self._consume_for_owner(scope, child)
            carried_run = self.carried.pop(child, None)
            if self._consume_deferred_or_carried(scope, child, own_match, carried_run):
                continue
            if child in self.steps or carried_run is not None:
                self._start_or_merge_pending(scope, child, carried_run)
            elif scope.pending is not None and self._continue_pending(
                scope, scope.pending, child
            ):
                continue
            if scope.trailing and (pending := scope.pending) is not None:
                child_end = self.matcher.ends[child]
                self.matcher.runs[pending.first] = child_end
                if child in self.matcher.qualifications:
                    self.matcher.record_span(pending.first, child, child_end)
        if scope.own_run is not None:
            self.check_references[parent] = scope.own_run.reference
        self._carry(parent, scope.pending)

    def _open_scope(self, parent: int) -> _SiblingScope:
        own_reference = self.check_references.get(parent)
        own_run = None
        if own_reference is not None:
            number = self.steps.get(parent)
            own_run = CheckRun(
                parent, own_reference, {parent}, set() if number is None else {number}
            )
        enclosing = (
            parent
            if parent in self.steps and parent not in self.matcher.deferred
            else self.enclosing_steps.get(parent)
        )
        enclosing_numbers: set[str] = set()
        ancestor = enclosing
        while ancestor is not None:
            if (number := self.steps[ancestor]) is not None:
                enclosing_numbers.add(number)
            ancestor = self.enclosing_steps[ancestor]
        return _SiblingScope(
            parent=parent,
            own_run=own_run,
            own_candidates=self.checks_by_step.get(
                None if parent == -1 else parent, []
            ),
            candidates=self.checks_by_step.get(enclosing, []),
            enclosing_numbers=enclosing_numbers,
        )

    def _consume_for_owner(self, scope: _SiblingScope, child: int) -> int | None:
        own_run = scope.own_run
        if own_run is None:
            return None
        matched_end = self.matcher.consume(child, scope.own_candidates, own_run)
        if matched_end is not None:
            if scope.parent == -1:
                scope.preamble_check_end = matched_end
            else:
                self.matcher.runs[scope.parent] = matched_end
        elif (
            child == scope.preamble_check_end and child in self.matcher.failure_sections
        ):
            scope.preamble_check_end = self.matcher.ends[child]
            self.matcher.record_span(-1, child, scope.preamble_check_end)
        elif child not in self.matcher.qualifications:
            own_run.reference.finish_open_sequence()
        return matched_end

    def _consume_deferred_or_carried(
        self,
        scope: _SiblingScope,
        child: int,
        own_match: int | None,
        carried_run: CheckRun | None,
    ) -> bool:
        carries_failure = (
            carried_run is not None
            and not carried_run.origins.isdisjoint(self.matcher.failure_sections)
        )
        if child not in self.matcher.deferred and not carries_failure:
            return False
        if scope.own_run is not None and own_match is not None:
            if carried_run is not None:
                scope.own_run.continue_from(carried_run)
            return True
        pending = scope.pending
        if pending is None:
            return False
        matched = self.matcher.consume(child, scope.candidates, pending)
        if matched is None:
            return False
        if carried_run is not None:
            pending.continue_from(carried_run)
        self._record_pending_match(scope, pending, matched)
        return True

    def _start_or_merge_pending(
        self, scope: _SiblingScope, child: int, carried_run: CheckRun | None
    ) -> None:
        origin = (
            carried_run.first
            if carried_run is not None and child not in self.steps
            else child
        )
        pending = scope.pending
        if pending is not None and (
            self.steps[pending.first] is None
            or self.steps[origin] is None
            or (child not in self.steps and not pending.reference)
        ):
            if pending.reference.incomplete:
                self.incomplete.update(pending.origins)
            scope.pending_started = False
            pending = None
        scope.trailing = pending is not None
        if pending is None:
            pending = CheckRun(origin)
        scope.pending = pending
        if (number := self.steps[origin]) is not None:
            pending.step_numbers.add(number)
        if (reference := self.check_references.pop(child, None)) is not None:
            pending.reference.extend(reference)
            pending.origins.add(child)
        if (reference := self.matcher.deferred.get(child)) is not None:
            pending.reference.extend(reference)
            pending.origins.add(child)
            matched = self.matcher.consume(
                child, scope.candidates, pending, standalone=True
            )
            if matched is not None:
                self.matcher.runs[pending.first] = matched
                scope.pending_started = True
        if carried_run is not None:
            pending.continue_from(carried_run)

    def _record_pending_match(
        self, scope: _SiblingScope, pending: CheckRun, matched_end: int
    ) -> None:
        self.matcher.runs[pending.first] = matched_end
        scope.trailing = scope.pending_started = True

    def _continue_pending(
        self, scope: _SiblingScope, pending: CheckRun, child: int
    ) -> bool:
        matched_end = self.matcher.consume(child, scope.candidates, pending)
        if matched_end is not None:
            self._record_pending_match(scope, pending, matched_end)
            return True
        if child not in self.matcher.qualifications:
            return self._finish_pending_boundary(scope, pending, child)
        if scope.pending_started and (
            child in self.matcher.independent
            or (
                child in self.named_exceptions
                and self.named_exceptions[child] not in pending.step_numbers
                and self.named_exceptions[child] not in scope.enclosing_numbers
            )
        ):
            pending.reference.finish_open_sequence()
        if child in self.matcher.independent and not pending.reference:
            scope.trailing = False
        return False

    def _finish_pending_boundary(
        self, scope: _SiblingScope, pending: CheckRun, child: int
    ) -> bool:
        reference = pending.reference
        if child in self.matcher.check_sections and reference:
            return True
        scope.trailing = False
        reference.finish_open_sequence()
        if reference.numbers or reference.counts:
            return True
        self._carry(scope.parent, pending)
        scope.pending_started = False
        scope.pending = None
        return False

    def _carry(self, parent: int, pending: CheckRun | None) -> None:
        if pending is None:
            return
        if pending.reference.ambiguous or pending.reference.empty_open_member:
            self.incomplete.update(pending.origins)
        if not pending.reference:
            return
        previous = self.carried.get(parent)
        if previous is not None and previous.reference.incomplete:
            self.incomplete.update(previous.origins)
        if parent == -1:
            if pending.reference.incomplete:
                self.incomplete.update(pending.origins)
        else:
            # Only the latest sequence remains in scope at the enclosing level.
            self.carried[parent] = pending


def step_runs(
    children: dict[int, list[int]],
    steps: dict[int, str | None],
    ends: dict[int, int],
    qualifications: set[int],
    restriction_wrappers: set[int],
    independent: set[int],
    check_references: dict[int, CheckReference],
    check_sections: dict[int, str],
    substantive_headings: set[int],
    platform_sections: set[int],
    enclosing_steps: dict[int, int | None],
    named_exceptions: dict[int, str],
    check_items: dict[int, list[CheckItem]],
    auxiliary: set[int],
    check_heading_references: dict[int, CheckReference],
    failure_sections: set[int],
    deferred: dict[int, CheckReference],
) -> tuple[
    dict[int, int],
    set[int],
    dict[int, dict[int, set[str]]],
    dict[int, dict[int, int]],
]:
    """Return run ends, incomplete origins, wrapper owners, and matched spans.

    Headings and origins are source lines; run and matched-span ends are
    exclusive. The root owner is -1. Register deferred owners in steps and
    consume pending check_references in place. Wrapper owners keep live sets
    of the step numbers in each matching run.
    """
    runs: dict[int, int] = {}
    check_spans: dict[int, dict[int, int]] = {}
    wrapper_owners: dict[int, dict[int, set[str]]] = {}
    incomplete: set[int] = set()
    checks_by_step: dict[int | None, list[int]] = {}
    for index in sorted(check_sections.keys() | check_items.keys() | platform_sections):
        if index in enclosing_steps:
            checks_by_step.setdefault(enclosing_steps[index], []).append(index)

    excluded = (
        steps.keys() | (qualifications - restriction_wrappers - independent) | auxiliary
    )
    steps.update(dict.fromkeys(deferred))
    matcher = CheckMatcher(
        children=children,
        ends=ends,
        qualifications=qualifications,
        independent=independent,
        excluded=excluded,
        check_sections=check_sections,
        substantive_headings=substantive_headings,
        platform_sections=platform_sections,
        check_items=check_items,
        auxiliary=auxiliary,
        check_heading_references=check_heading_references,
        failure_sections=failure_sections,
        deferred=deferred,
        runs=runs,
        wrapper_owners=wrapper_owners,
        check_spans=check_spans,
    )
    walker = _RunWalker(
        matcher,
        steps,
        check_references,
        enclosing_steps,
        named_exceptions,
        checks_by_step,
        incomplete,
    )
    for parent, siblings in reversed(children.items()):
        walker.walk_siblings(parent, siblings)
    if (preamble := check_references.get(-1)) is not None and preamble.incomplete:
        incomplete.add(-1)
    return runs, incomplete, wrapper_owners, check_spans


@dataclass
class _SpanResolver:
    matched: dict[int, dict[int, int]]
    scoped_requests: list[int]
    failures: set[int]
    parents: dict[int, int]
    ends: dict[int, int]
    wrapper_qualifications: dict[int, set[int]]
    scheduled: int = 0

    def _reserve(self, count: int) -> None:
        self.scheduled += count
        markdown.check_expansion(
            self.scheduled * _CHECK_SPAN_BYTES, markdown.MAX_EXPANDED_SECTION_BYTES
        )

    def walk_owner(self, owner: int) -> dict[int, int]:
        spans: dict[int, int] = {}
        self._reserve(len(self.matched[owner]))
        pending = list(self.matched[owner].items())
        seen_requests = {owner}
        while pending:
            first, last = pending.pop()
            if last <= spans.get(first, first):
                continue
            spans[first] = last
            self._schedule_dependencies(first, last, seen_requests, pending)
        return spans

    def _schedule_dependencies(
        self,
        first: int,
        last: int,
        seen_requests: set[int],
        pending: list[tuple[int, int]],
    ) -> None:
        beginning = bisect_left(self.scoped_requests, first)
        end = bisect_left(self.scoped_requests, last, lo=beginning)
        for index in range(beginning, end):
            request = self.scoped_requests[index]
            if request not in seen_requests:
                seen_requests.add(request)
                self._reserve(len(self.matched[request]))
                pending.extend(self.matched[request].items())
        failure_line = last
        if first in self.wrapper_qualifications:
            qualifiers = self.wrapper_qualifications[first]
            self._reserve(len(qualifiers))
            pending.extend((index, self.ends[index]) for index in qualifiers)
            # The next peer can govern the checks even if the full wrapper is not copied.
            failure_line = self.ends[first]
        if (
            failure_line in self.failures
            and self.parents[failure_line] == self.parents[first]
        ):
            self._reserve(1)
            pending.append((failure_line, self.ends[failure_line]))


def resolve_check_spans(
    matched: dict[int, dict[int, int]],
    owners: set[int],
    qualifications: set[int],
    failures: set[int],
    parents: dict[int, int],
    ends: dict[int, int],
    wrapper_qualifications: dict[int, set[int]],
) -> dict[int, dict[int, int]]:
    """Expand matched source-line spans through their check and wrapper dependencies.

    Ends are exclusive. Charge queued intervals cumulatively across owners and
    raise SectionBudgetExceeded before enqueueing over the expansion limit.
    """
    resolver = _SpanResolver(
        matched=matched,
        scoped_requests=sorted((qualifications | failures) & matched.keys()),
        failures=failures,
        parents=parents,
        ends=ends,
        wrapper_qualifications=wrapper_qualifications,
    )
    return {owner: resolver.walk_owner(owner) for owner in owners & matched.keys()}

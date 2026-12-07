"""Resolve numbered, counted and consecutive checks into procedure spans."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field, replace

from . import markdown
from .check_matching import CheckItem, CheckReference

# Account for the queued interval and its entry in the per-owner span dictionary.
_CHECK_SPAN_BYTES = 128


@dataclass
class CheckRun:
    first: int
    reference: CheckReference = field(default_factory=CheckReference)
    origins: set[int] = field(default_factory=set)
    step_numbers: set[str] = field(default_factory=set)

    def continue_from(self, other: CheckRun) -> None:
        self.reference.extend(other.reference)
        self.origins.update(other.origins)
        self.step_numbers.update(other.step_numbers)


def _consume_items(
    items: list[CheckItem],
    reference: CheckReference,
    named_only: bool,
    owns_list: bool,
) -> bool:
    matched = False
    for item in items:
        if item.match(reference, named_only):
            matched = True
        elif owns_list and not named_only and item.imperative and item.following:
            reference.extend(item.following, chained=True)
    return matched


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
    runs: dict[int, int] = {}
    check_spans: dict[int, dict[int, int]] = {}
    wrapper_owners: dict[int, dict[int, set[str]]] = {}
    incomplete: set[int] = set()
    carried: dict[int, CheckRun] = {}
    checks_by_step: dict[int | None, list[int]] = {}
    for index in sorted(check_sections.keys() | check_items.keys() | platform_sections):
        if index in enclosing_steps:
            checks_by_step.setdefault(enclosing_steps[index], []).append(index)

    excluded = (
        steps.keys() | (qualifications - restriction_wrappers - independent) | auxiliary
    )
    steps.update(dict.fromkeys(deferred))

    def record_span(owner: int, first: int, last: int) -> None:
        spans = check_spans.setdefault(owner, {})
        spans[first] = max(last, spans.get(first, first))

    def consume_checks(
        heading: int,
        candidates: list[int],
        run: CheckRun,
        named_only: bool = False,
        probe: bool = False,
        standalone: bool = False,
    ) -> int | None:
        reference = run.reference
        named_only |= heading in independent and not reference.platform
        if (
            (not reference and not reference.definitions)
            or heading in excluded
            or (named_only and not reference.numbers)
        ):
            return None
        number = check_sections.get(heading)
        siblings = children.get(heading, [])
        items = check_items.get(heading, [])
        position = bisect_right(candidates, heading)
        has_check_children = (
            position < len(candidates) and candidates[position] < ends[heading]
        )
        substantive = heading in substantive_headings
        leaf_check = (
            not items and not has_check_children and (substantive or not siblings)
        )
        prerequisite = check_heading_references.get(heading)
        check_heading = (
            not standalone and number is not None and (bool(number) or leaf_check)
        )
        if probe:
            if (
                (
                    check_heading
                    and substantive
                    and reference.accepts(number or "", heading, named_only)
                )
                or (
                    heading in platform_sections
                    and reference.platform
                    and reference.accepts("", heading, named_only)
                )
                or any(item.accepts(reference, named_only) for item in items)
            ):
                return ends[heading]
            if has_check_children:
                for child in siblings:
                    if (
                        consume_checks(child, candidates, run, named_only, probe=True)
                        is not None
                    ):
                        return ends[heading]
                    if (
                        run.reference.open_ended
                        and run.reference.matched_open
                        and child not in qualifications
                        and child not in check_sections
                        and child not in auxiliary
                    ):
                        run = replace(
                            run, reference=replace(run.reference, open_ended=False)
                        )
            return None
        has_prerequisites = prerequisite is not None or heading in deferred
        if (
            not standalone
            and has_prerequisites
            and (items or has_check_children)
            and consume_checks(heading, candidates, run, named_only, probe=True) is None
        ):
            return None
        matched_heading = bool(
            check_heading
            and CheckItem(heading, number or "", prerequisite, substantive).match(
                reference, named_only
            )
        )
        if items or has_check_children:
            if not standalone and not matched_heading and prerequisite is not None:
                # A wrapper's title precedes its items and child headings.
                reference.extend(prerequisite, chained=True)
            # The full list will be delivered when its wrapper matches the request.
            matched_items = _consume_items(
                items, reference, named_only, standalone or has_prerequisites
            )
            end: int | None = None
            if matched_heading:
                end = ends[heading]
            elif matched_items:
                end = siblings[0] if siblings else ends[heading]
            if has_check_children:
                for child in siblings:
                    if not run.reference and not run.reference.definitions:
                        break
                    matched = consume_checks(child, candidates, run, named_only)
                    if matched is not None:
                        end = matched if end is None else max(end, matched)
                    elif (
                        not matched_heading
                        and child not in qualifications
                        and child not in check_sections
                        and child not in auxiliary
                    ):
                        run.reference.finish_open_sequence()
            if end is not None:
                wrapper_owners.setdefault(heading, {})[run.first] = run.step_numbers
                for child in siblings:
                    if child in failure_sections:
                        failure_end = max(ends[child], runs.get(child, 0))
                        end = max(end, failure_end)
                        record_span(run.first, child, ends[child])
                record_span(
                    run.first,
                    heading,
                    ends[heading] if matched_heading or not siblings else siblings[0],
                )
                return end
            return None
        if matched_heading or (
            number is None
            and heading in platform_sections
            and reference.platform
            and reference.match("", heading, named_only)
        ):
            record_span(run.first, heading, ends[heading])
            return ends[heading]
        return None

    def carry(parent: int, pending: CheckRun | None) -> None:
        if pending is None:
            return
        if pending.reference.ambiguous or pending.reference.empty_open_member:
            incomplete.update(pending.origins)
        if not pending.reference:
            return
        previous = carried.get(parent)
        if previous is not None and previous.reference.incomplete:
            incomplete.update(previous.origins)
        if parent == -1:
            if pending.reference.incomplete:
                incomplete.update(pending.origins)
        else:
            # Only the latest sequence remains in scope at the enclosing level.
            carried[parent] = pending

    for parent, siblings in reversed(children.items()):
        trailing = False
        pending: CheckRun | None = None
        own_reference = check_references.get(parent)
        own_run = None
        if own_reference is not None:
            number = steps.get(parent)
            own_run = CheckRun(
                parent, own_reference, {parent}, set() if number is None else {number}
            )
        pending_started = False
        preamble_check_end = -1
        enclosing = (
            parent
            if parent in steps and parent not in deferred
            else enclosing_steps.get(parent)
        )
        enclosing_numbers: set[str] = set()
        ancestor = enclosing
        while ancestor is not None:
            if (number := steps[ancestor]) is not None:
                enclosing_numbers.add(number)
            ancestor = enclosing_steps[ancestor]
        for child in siblings:
            if child in auxiliary:
                continue
            if own_run is not None:
                matched_end = consume_checks(
                    child,
                    checks_by_step.get(None if parent == -1 else parent, []),
                    own_run,
                )
                if matched_end is not None:
                    if parent == -1:
                        preamble_check_end = matched_end
                    else:
                        runs[parent] = matched_end
                elif child == preamble_check_end and child in failure_sections:
                    preamble_check_end = ends[child]
                    record_span(-1, child, preamble_check_end)
                elif child not in qualifications:
                    own_run.reference.finish_open_sequence()
            carried_run = carried.pop(child, None)
            carries_failure = carried_run is not None and not (
                carried_run.origins.isdisjoint(failure_sections)
            )
            if child in deferred or carries_failure:
                if own_run is not None and matched_end is not None:
                    if carried_run is not None:
                        own_run.continue_from(carried_run)
                    continue
                if pending is not None:
                    matched = consume_checks(
                        child, checks_by_step.get(enclosing, []), pending
                    )
                    if matched is not None:
                        if carried_run is not None:
                            pending.continue_from(carried_run)
                        runs[pending.first] = matched
                        trailing = pending_started = True
                        continue
            if child in steps or carried_run is not None:
                origin = (
                    carried_run.first
                    if carried_run is not None and child not in steps
                    else child
                )
                if pending is not None and (
                    steps[pending.first] is None
                    or steps[origin] is None
                    or (child not in steps and not pending.reference)
                ):
                    if pending.reference.incomplete:
                        incomplete.update(pending.origins)
                    pending_started = False
                    pending = None
                trailing = pending is not None
                if pending is None:
                    pending = CheckRun(origin)
                if (number := steps[origin]) is not None:
                    pending.step_numbers.add(number)
                if (reference := check_references.pop(child, None)) is not None:
                    pending.reference.extend(reference)
                    pending.origins.add(child)
                if (reference := deferred.get(child)) is not None:
                    pending.reference.extend(reference)
                    pending.origins.add(child)
                    if (
                        matched := consume_checks(
                            child,
                            checks_by_step.get(enclosing, []),
                            pending,
                            standalone=True,
                        )
                    ) is not None:
                        runs[pending.first] = matched
                        pending_started = True
                if carried_run is not None:
                    pending.continue_from(carried_run)
            elif pending is not None:
                reference = pending.reference
                matched_end = consume_checks(
                    child, checks_by_step.get(enclosing, []), pending
                )
                if matched_end is not None:
                    runs[pending.first] = matched_end
                    trailing = pending_started = True
                    continue
                if child not in qualifications:
                    if child in check_sections and reference:
                        continue
                    trailing = False
                    reference.finish_open_sequence()
                    if reference.numbers or reference.counts:
                        continue
                    carry(parent, pending)
                    pending_started = False
                    pending = None
                else:
                    if pending_started and (
                        child in independent
                        or (
                            child in named_exceptions
                            and named_exceptions[child] not in pending.step_numbers
                            and named_exceptions[child] not in enclosing_numbers
                        )
                    ):
                        reference.finish_open_sequence()
                    if child in independent and not reference:
                        trailing = False
            if trailing and pending is not None:
                runs[pending.first] = ends[child]
                if child in qualifications:
                    record_span(pending.first, child, ends[child])
        if own_run is not None:
            check_references[parent] = own_run.reference
        carry(parent, pending)
    if (preamble := check_references.get(-1)) is not None and preamble.incomplete:
        incomplete.add(-1)
    return runs, incomplete, wrapper_owners, check_spans


def resolve_check_spans(
    matched: dict[int, dict[int, int]],
    owners: set[int],
    qualifications: set[int],
    failures: set[int],
    parents: dict[int, int],
    ends: dict[int, int],
    wrapper_qualifications: dict[int, set[int]],
) -> dict[int, dict[int, int]]:
    scheduled = 0

    def reserve_spans(count: int) -> None:
        nonlocal scheduled
        scheduled += count
        markdown.check_expansion(
            scheduled * _CHECK_SPAN_BYTES, markdown.MAX_EXPANDED_SECTION_BYTES
        )

    resolved = {}
    scoped_requests = sorted((qualifications | failures) & matched.keys())
    for owner in owners & matched.keys():
        spans: dict[int, int] = {}
        reserve_spans(len(matched[owner]))
        pending = list(matched[owner].items())
        seen_requests = {owner}
        while pending:
            first, last = pending.pop()
            if last <= spans.get(first, first):
                continue
            spans[first] = last
            beginning = bisect_left(scoped_requests, first)
            end = bisect_left(scoped_requests, last, lo=beginning)
            for index in range(beginning, end):
                request = scoped_requests[index]
                if request not in seen_requests:
                    seen_requests.add(request)
                    reserve_spans(len(matched[request]))
                    pending.extend(matched[request].items())
            if first in wrapper_qualifications:
                reserve_spans(len(wrapper_qualifications[first]))
                pending.extend(
                    (index, ends[index]) for index in wrapper_qualifications[first]
                )
                # Only the wrapper's introduction and matched branches are copied.
                # Its next peer can still govern the checks inside it.
                last = ends[first]
            if last in failures and parents[last] == parents[first]:
                reserve_spans(1)
                pending.append((last, ends[last]))
        resolved[owner] = spans
    return resolved

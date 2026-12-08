"""Resolve which procedure runs own platform restrictions and named exceptions."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .markdown import MAX_EXPANDED_SECTION_BYTES, check_expansion
from .section_scope import platform_restriction_owners

if TYPE_CHECKING:
    from .heading_tree import Heading


@dataclass(frozen=True)
class QualificationLayout:
    """Source-ordered heading topology and exclusive subtree ends."""

    headings: dict[int, Heading]
    children: dict[int, list[int]]
    parents: dict[int, int]
    ends: dict[int, int]


@dataclass
class _PlatformClaims:
    layout: QualificationLayout
    step_ends: dict[int, int]
    shared_restrictions: set[int]
    restriction_prose: dict[int, dict[int, list[str]]]
    incomplete_steps: set[int]
    attached: dict[int, list[int]] = field(default_factory=dict)

    def attach_in_scope(
        self, siblings: list[int], later_waiver: int, nonprocedures: set[int]
    ) -> None:
        procedure_indices = set(siblings) - nonprocedures
        procedures = sorted(procedure_indices)
        previous, previous_end = None, -1
        for sibling in siblings:
            if sibling > later_waiver:
                break
            end = max(self.layout.ends[sibling], self.step_ends.get(sibling, -1))
            if sibling in procedure_indices:
                previous = (sibling, self.layout.headings[sibling].normalized_title)
                previous_end = end
                continue
            if (
                sibling not in self.shared_restrictions
                or not self.layout.headings[sibling].is_platform
                or (previous is not None and previous_end != sibling)
            ):
                continue
            position = bisect_left(procedures, end)
            following = None
            if position < len(procedures) and procedures[position] <= later_waiver:
                index = procedures[position]
                following = (index, self.layout.headings[index].normalized_title)
            if self._attach_to_owner(sibling, previous, following):
                previous_end = end
            if previous is not None or following is not None:
                self.shared_restrictions.remove(sibling)

    def _attach_to_owner(
        self,
        sibling: int,
        previous: tuple[int, str] | None,
        following: tuple[int, str] | None,
    ) -> bool:
        owners = platform_restriction_owners(
            self.layout.headings[sibling].normalized_title,
            self.restriction_prose.get(sibling, {}),
            previous,
            following,
        )
        if owners is None or len(owners) > 1:
            self.incomplete_steps.add(sibling)
            self.incomplete_steps.update(
                neighbor[0] for neighbor in (previous, following) if neighbor
            )
            return False
        if not owners:
            return False
        (owner,) = owners
        self.attached.setdefault(owner, []).append(sibling)
        return previous is not None and owner == previous[0]


def attach_platform_restrictions(
    layout: QualificationLayout,
    local_waiver_branches: dict[int, int],
    excluded_scopes: set[int],
    nonprocedures: set[int],
    step_ends: dict[int, int],
    shared_restrictions: set[int],
    restriction_prose: dict[int, dict[int, list[str]]],
    incomplete_steps: set[int],
) -> dict[int, list[int]]:
    """Attach local owners, updating the shared pool and incomplete scopes."""
    claims = _PlatformClaims(
        layout, step_ends, shared_restrictions, restriction_prose, incomplete_steps
    )
    for scope, later_waiver in local_waiver_branches.items():
        if scope not in excluded_scopes:
            claims.attach_in_scope(layout.children[scope], later_waiver, nonprocedures)
    return claims.attached


@dataclass(frozen=True)
class _NamedRuns:
    owners: dict[int, int]
    run_numbers: dict[int, set[str]]
    steps_by_scope: dict[int, dict[str, list[int]]]
    nested_by_scope: dict[tuple[int, str], set[int]]


def _index_named_runs(
    layout: QualificationLayout, step_numbers: dict[int, str], step_ends: dict[int, int]
) -> _NamedRuns:
    owners: dict[int, int] = {}
    run_numbers: dict[int, set[str]] = {}
    steps_by_scope: dict[int, dict[str, list[int]]] = {}
    for parent, siblings in layout.children.items():
        by_number = steps_by_scope.setdefault(parent, {})
        run_start, run_end = -1, -1
        for child in siblings:
            if (number := step_numbers.get(child)) is None:
                continue
            if child >= run_end:
                run_start, run_end = child, step_ends.get(child, child)
            owners[child] = run_start
            run_numbers.setdefault(run_start, set()).add(number)
            by_number.setdefault(number, []).append(child)

    nested_by_scope: dict[tuple[int, str], set[int]] = {}
    for step, number in step_numbers.items():
        owner = owners[step]
        ancestor = layout.parents[step]
        while ancestor != -1:
            outer_owner = owners.get(ancestor, ancestor)
            if step < step_ends.get(outer_owner, ancestor):
                owner = outer_owner
            scope = layout.parents[ancestor]
            nested_by_scope.setdefault((scope, number), set()).add(owner)
            ancestor = scope
    return _NamedRuns(owners, run_numbers, steps_by_scope, nested_by_scope)


def _owners_for_named_exception(
    runs: _NamedRuns,
    parents: dict[int, int],
    step_numbers: dict[int, str],
    wrapper_owners: dict[int, dict[int, set[str]]],
    parent: int,
    child: int,
    number: str,
) -> tuple[Collection[int], bool]:
    """Return matching owners and whether a shared fallback incurs a title charge."""
    if matches := runs.steps_by_scope[parent].get(number):
        step = matches[max(0, bisect_right(matches, child) - 1)]
        return (runs.owners[step],), False
    scope = parent
    while True:
        if step_numbers.get(scope) == number:
            return (runs.owners[scope],), False
        matching_runs = {
            run_owner
            for first, requesting in wrapper_owners.get(scope, {}).items()
            if (run_owner := runs.owners.get(first)) is not None
            and (number in runs.run_numbers[run_owner] or number in requesting)
        }
        if matching_runs:
            return matching_runs, False
        local = runs.steps_by_scope[scope].get(number)
        nested = runs.nested_by_scope.get((scope, number))
        if local or nested:
            applicable = {runs.owners[step] for step in local or ()}
            applicable.update(nested or ())
            return applicable, len(applicable) > 1
        if scope == -1:
            return (), False
        scope = parents[scope]


def named_step_qualifications(
    layout: QualificationLayout,
    named_exceptions: dict[int, str],
    step_numbers: dict[int, str],
    step_ends: dict[int, int],
    wrapper_owners: dict[int, dict[int, set[str]]],
) -> dict[int, tuple[int, ...]]:
    """Bind named exceptions in source order and bound shared title expansion."""
    if not named_exceptions:
        return {}
    runs = _index_named_runs(layout, step_numbers, step_ends)
    qualifications: dict[int, list[int]] = {}
    shared_title_bytes = 0
    for parent, siblings in layout.children.items():
        for child in siblings:
            if (number := named_exceptions.get(child)) is None:
                continue
            owners, charge_title = _owners_for_named_exception(
                runs,
                layout.parents,
                step_numbers,
                wrapper_owners,
                parent,
                child,
                number,
            )
            if charge_title:
                shared_title_bytes += len(layout.headings[child].title.encode()) * len(
                    owners
                )
                check_expansion(shared_title_bytes, MAX_EXPANDED_SECTION_BYTES)
            for owner in owners:
                qualifications.setdefault(owner, []).append(child)
    return {step: tuple(sorted(entries)) for step, entries in qualifications.items()}

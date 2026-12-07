"""Classify CommonMark heading subtrees for complete procedure selection."""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from dataclasses import dataclass

from markdown_it.token import Token

from .check_matching import CheckItem, CheckReference
from .markdown import MAX_EXPANDED_SECTION_BYTES, check_expansion
from .procedure_checks import resolve_check_spans, step_runs
from .section_scope import joined_spans, platform_restriction_owners, uncovered_spans

_STEP_ID = r"(\d+(?:\.\d+)*)\b"
_STEP = re.compile(rf"^step\s+{_STEP_ID}", re.IGNORECASE)
_NUMBERED_STEP = re.compile(r"^([0-9]+)\.[ \t]+(?=\S)")
_PROCEDURE_TITLE = re.compile(r"\bprocedure(?:\s*(?:$|:)|\s+for\b)")
_STEP_NUMBER_SUFFIX = re.compile(r"\s*(?:(?:of\s+|/\s*)\d+\b|\(of\s+\d+\s*\))")
_STEP_EXCEPTION = re.compile(rf"^exceptions?\s+for\s+step\s+{_STEP_ID}")
_PLATFORM_HEADING = re.compile(r"^only\s+on\b", re.IGNORECASE)
_AUXILIARY_HEADING = re.compile(r"^appendi(?:x|ces)\b")
_RETIRED_EXAMPLE = re.compile(r"^(?:retired|obsolete|superseded)\s+examples?\b")
_FILE_WIDE_EXCEPTION = re.compile(
    r"^exceptions?\s+for\s+(?:all\s+procedures|(?:the|this|entire)\s+(?:file|document|runbook))\b"
)
CHECK_HEADING = re.compile(
    r"^(?:(?:required|platform|final)\s+)*(?:checks?|verification)\b(?:\s+([0-9]+)\b)?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Heading:
    level: int
    title: str
    end: int
    normalized_title: str
    is_platform: bool
    step: str | None
    check_number: str | None
    auxiliary: bool

    @property
    def introduces_numbered_steps(self) -> bool:
        return _PROCEDURE_TITLE.search(self.normalized_title) is not None

    @property
    def has_step_instruction(self) -> bool:
        if self.step is None:
            return False
        step = _STEP.match(self.normalized_title)
        end = step.end() if step else len(self.step)
        if numbering := _STEP_NUMBER_SUFFIX.match(self.normalized_title, end):
            end = numbering.end()
        return any(char.isalnum() for char in self.normalized_title[end:])

    @classmethod
    def from_inline(
        cls, level: int, end: int, inline: Token, visible: str, numbered_steps: bool
    ) -> Heading:
        title = visible.lstrip()
        normalized = title.casefold()
        step = _STEP.match(title)
        if step is None and numbered_steps:
            step = _NUMBERED_STEP.match(title)
        check = CHECK_HEADING.match(title)
        return cls(
            level,
            inline.content,
            end,
            normalized,
            bool(_PLATFORM_HEADING.match(title)),
            step[1] if step else None,
            (check[1] or "") if check else None,
            bool(
                _RETIRED_EXAMPLE.match(normalized)
                or _AUXILIARY_HEADING.match(normalized)
            ),
        )


@dataclass(frozen=True)
class HeadingTree:
    ends: dict[int, int]
    children: dict[int, list[int]]
    restrictive: set[int]
    qualification_checks: dict[int, list[tuple[int, int]]]
    qualifications: dict[int, tuple[int, ...]]
    attached_restrictions: dict[int, list[int]]
    file_wide_exceptions: set[int]
    step_ends: dict[int, int]
    procedure_checks: dict[int, list[tuple[int, int]]]
    preamble_checks: dict[int, int]
    preamble_check_spans: list[tuple[int, int]]
    required_ends: dict[int, int | None]
    step_qualifications: dict[int, tuple[int, ...]]
    parents: dict[int, int]
    auxiliary: set[int]
    ordinary_topics: set[int]

    def ancestors(self, index: int) -> tuple[int, ...]:
        parents = []
        while (index := self.parents[index]) != -1:
            parents.append(index)
        return tuple(reversed(parents))

    def qualification_spans(self, index: int) -> list[tuple[int, int]]:
        return joined_spans(
            [(index, self.ends[index]), *self.qualification_checks.get(index, ())]
        )

    def document_restriction_spans(self) -> list[tuple[int, int]]:
        spans: dict[int, int] = {}
        checks: list[tuple[int, int]] = []
        scopes: set[int] = set()
        for index in self.file_wide_exceptions:
            ancestors = self.ancestors(index)
            for ancestor in ancestors:
                spans.setdefault(ancestor, self.children[ancestor][0])
            scopes.update(ancestors)
            spans[index] = self.ends[index]
            checks.extend(self.qualification_checks.get(index, ()))
        if self.file_wide_exceptions:
            scopes.add(-1)
        for scope in scopes:
            for restriction in self.qualifications[scope]:
                if restriction in self.restrictive:
                    spans[restriction] = self.ends[restriction]
                    checks.extend(self.qualification_checks.get(restriction, ()))
        end = -1
        result = []
        for first, last in sorted(spans.items()):
            if first >= end:
                result.append((first, last))
                end = last
        result.extend(uncovered_spans(joined_spans(checks), joined_spans(result)))
        return sorted(result)


def _is_shared_condition(title: str, parent: str | None) -> bool:
    title = title.rstrip().removesuffix(":").rstrip()
    if title in {"scope", "limitation", "limitations"}:
        return True
    label, separator, scope = title.partition(" for ")
    return label in {"prerequisite", "prerequisites"} and (
        not separator
        or parent is not None
        and scope == parent.rstrip().removesuffix(":").rstrip()
    )


def classify_headings(
    headings: dict[int, Heading],
    end: int,
    check_references: dict[int, CheckReference],
    platform_sections: set[int],
    check_items: dict[int, list[CheckItem]],
    substantive_headings: set[int],
    check_heading_references: dict[int, CheckReference],
    list_prerequisites: dict[int, CheckReference],
    restriction_prose: dict[int, dict[int, list[str]]],
) -> HeadingTree:
    ends, children = _subtree_boundaries(headings, end)
    titles = {index: heading.normalized_title for index, heading in headings.items()}
    exceptions = {
        index for index, title in titles.items() if re.match(r"^exceptions?\b", title)
    }
    restrictive = {
        index
        for index, title in titles.items()
        if re.match(r"^(?:only|unless|except)\b", title)
    }
    parents = {
        child: parent for parent, siblings in children.items() for child in siblings
    }
    auxiliary = {index for index, heading in headings.items() if heading.auxiliary}
    auxiliary_subtrees = auxiliary.copy()
    for index, parent in parents.items():
        if parent in auxiliary_subtrees:
            auxiliary_subtrees.add(index)
    step_numbers = {
        index: heading.step
        for index, heading in headings.items()
        if heading.step is not None and index not in auxiliary_subtrees
    }
    procedure_owners: dict[int, str | None] = dict(step_numbers)
    for index in check_references:
        if index in headings:
            procedure_owners.setdefault(index, None)
    enclosing_steps: dict[int, int | None] = {}
    for index, parent in parents.items():
        enclosing_steps[index] = (
            parent if parent in procedure_owners else enclosing_steps.get(parent)
        )
    independent = _parallel_restrictions(children, headings)
    check_sections = {}
    for index, title in titles.items():
        if match := CHECK_HEADING.match(title):
            check_sections[index] = match[1] or ""
            if any(character.isalnum() for character in title[match.end() :]):
                substantive_headings.add(index)
    deferred = {
        index: reference
        for index, reference in check_heading_references.items()
        if index in check_sections and index not in procedure_owners
    }
    for index, reference in list_prerequisites.items():
        if index in procedure_owners:
            continue
        combined = CheckReference()
        if prerequisite := deferred.get(index):
            combined.extend(prerequisite)
        combined.extend(reference)
        deferred[index] = combined
    exceptions.difference_update(auxiliary_subtrees)
    shared_conditions = {
        index
        for index, title in titles.items()
        if _is_shared_condition(title, titles.get(parents[index]))
    } - auxiliary_subtrees
    named_exceptions = {
        index: match[1]
        for index in exceptions
        if (match := _STEP_EXCEPTION.match(titles[index]))
    }
    failure_sections = {
        index for index, title in titles.items() if re.match(r"^on\s+failure\b", title)
    }
    shared_exceptions = exceptions.difference(named_exceptions)
    file_wide_exceptions = {
        index
        for index in shared_exceptions
        if _FILE_WIDE_EXCEPTION.match(titles[index])
    }
    ordinary_procedures = procedure_owners.keys() - step_numbers.keys() - restrictive
    required_ends: dict[int, int | None] = {
        line: ends[parents.get(owner, -1)]
        for requests in (check_references, check_heading_references, list_prerequisites)
        for owner, reference in requests.items()
        for line in reference.intact_scope_lines
    }
    step_ends, incomplete_steps, wrapper_owners, matched_checks = step_runs(
        children,
        procedure_owners,
        ends,
        exceptions | restrictive,
        restrictive - independent,
        independent,
        check_references,
        check_sections,
        substantive_headings,
        platform_sections,
        enclosing_steps,
        named_exceptions,
        check_items,
        auxiliary,
        check_heading_references,
        failure_sections,
        deferred,
    )
    shared_exceptions.difference_update(file_wide_exceptions)
    scoped_restrictions = restrictive - independent - auxiliary_subtrees
    shared_restrictions = scoped_restrictions.copy()
    supporting_headings = (
        restrictive | exceptions | shared_conditions | auxiliary_subtrees
    )
    waiver_parents = {parents[index] for index in exceptions}
    local_waiver_branches: dict[int, int] = {}
    for parent in {parents[index] for index in shared_exceptions} - {-1}:
        if parent in substantive_headings and parent not in supporting_headings:
            scope = parents[parent]
            local_waiver_branches[scope] = max(
                parent, local_waiver_branches.get(scope, -1)
            )
    document_waiver_scopes = _ancestor_scopes(file_wide_exceptions, parents)
    attached_restrictions: dict[int, list[int]] = {}
    for scope, later_waiver in local_waiver_branches.items():
        if scope in waiver_parents or scope in document_waiver_scopes:
            continue
        siblings = children[scope]
        procedure_indices = set(siblings) - supporting_headings - check_sections.keys()
        procedures = sorted(procedure_indices)
        previous, previous_end = None, -1
        for sibling in siblings:
            if sibling > later_waiver:
                break
            end = max(ends[sibling], step_ends.get(sibling, -1))
            if sibling in procedure_indices:
                previous, previous_end = (sibling, titles[sibling]), end
            elif (
                sibling in shared_restrictions
                and headings[sibling].is_platform
                and (previous is None or previous_end == sibling)
            ):
                position = bisect_left(procedures, end)
                following = None
                if position < len(procedures) and procedures[position] <= later_waiver:
                    index = procedures[position]
                    following = (index, titles[index])
                owners = platform_restriction_owners(
                    titles[sibling],
                    restriction_prose.get(sibling, {}),
                    previous,
                    following,
                )
                if owners is None or len(owners) > 1:
                    incomplete_steps.add(sibling)
                    incomplete_steps.update(
                        neighbor[0] for neighbor in (previous, following) if neighbor
                    )
                elif owners:
                    (owner,) = owners
                    attached_restrictions.setdefault(owner, []).append(sibling)
                    if previous is not None and owner == previous[0]:
                        previous_end = end
                if previous is not None or following is not None:
                    shared_restrictions.remove(sibling)
    waiver_scopes = _ancestor_scopes(exceptions, parents)
    shared_qualifications = shared_exceptions | shared_conditions
    qualifications = {}
    for parent, siblings in children.items():
        end_of_steps = -1
        inherited = []
        has_waiver = parent in waiver_scopes
        for child in siblings:
            if child in shared_qualifications or (
                child >= end_of_steps
                and child in shared_restrictions
                and (has_waiver or child not in children)
            ):
                inherited.append(child)
            end_of_steps = step_ends.get(child, end_of_steps)
        qualifications[parent] = tuple(inherited)
    scoped_qualifications = scoped_restrictions | exceptions | shared_conditions
    scope_owners = scoped_qualifications | failure_sections
    for owner, spans in tuple(matched_checks.items()):
        ancestor = parents.get(owner, -1)
        while ancestor != -1:
            if ancestor in scope_owners:
                inherited_checks = matched_checks.setdefault(ancestor, {})
                for first, last in spans.items():
                    inherited_checks[first] = max(
                        last, inherited_checks.get(first, first)
                    )
            ancestor = parents[ancestor]
    resolved_checks = resolve_check_spans(
        matched_checks,
        {-1} | scope_owners | ordinary_procedures,
        scoped_qualifications,
        failure_sections,
        parents,
        ends,
        {
            wrapper: set(qualifications.get(wrapper, ())).union(
                child
                for child in children.get(wrapper, ())
                if child in shared_restrictions
            )
            for wrapper in wrapper_owners
        },
    )
    required_ends.update(dict.fromkeys(incomplete_steps))
    structured = procedure_owners.keys() | check_sections.keys() | supporting_headings
    structured_scopes = structured | _ancestor_scopes(structured, parents)
    ordinary_topics = (children.keys() & headings.keys()) - structured_scopes
    preamble_checks = resolved_checks.get(-1, {})
    return HeadingTree(
        ends,
        children,
        restrictive,
        {
            index: joined_spans(list(resolved_checks[index].items()))
            for index in scoped_qualifications & resolved_checks.keys()
        },
        qualifications,
        attached_restrictions,
        file_wide_exceptions,
        step_ends,
        {
            index: joined_spans(list(resolved_checks[index].items()))
            for index in ordinary_procedures & resolved_checks.keys()
        },
        dict(joined_spans(list(preamble_checks.items()))),
        joined_spans(
            [
                *preamble_checks.items(),
                *(
                    (wrapper, ends[wrapper])
                    for wrapper, owners in wrapper_owners.items()
                    if -1 in owners
                ),
            ]
        ),
        required_ends,
        _named_step_qualifications(
            children,
            named_exceptions,
            headings,
            step_numbers,
            step_ends,
            parents,
            wrapper_owners,
        ),
        parents,
        auxiliary,
        ordinary_topics,
    )


def _ancestor_scopes(headings: set[int], parents: dict[int, int]) -> set[int]:
    scopes: set[int] = set()
    for index in headings:
        parent = parents[index]
        while parent not in scopes:
            scopes.add(parent)
            if parent == -1:
                break
            parent = parents[parent]
    return scopes


def _named_step_qualifications(
    children: dict[int, list[int]],
    named_exceptions: dict[int, str],
    headings: dict[int, Heading],
    step_numbers: dict[int, str],
    step_ends: dict[int, int],
    parents: dict[int, int],
    wrapper_owners: dict[int, dict[int, set[str]]],
) -> dict[int, tuple[int, ...]]:
    if not named_exceptions:
        return {}
    qualifications: dict[int, list[int]] = {}
    owners: dict[int, int] = {}
    run_numbers: dict[int, set[str]] = {}
    steps_by_scope: dict[int, dict[str, list[int]]] = {}
    for parent, siblings in children.items():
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
    for step in step_numbers:
        owner = owners[step]
        ancestor = parents[step]
        while ancestor != -1:
            outer_owner = owners.get(ancestor, ancestor)
            if step < step_ends.get(outer_owner, ancestor):
                owner = outer_owner
            scope = parents[ancestor]
            nested_by_scope.setdefault((scope, step_numbers[step]), set()).add(owner)
            ancestor = scope

    shared_title_bytes = 0
    for parent, siblings in children.items():
        for child in siblings:
            if (number := named_exceptions.get(child)) is None:
                continue
            if matches := steps_by_scope[parent].get(number):
                step = matches[max(0, bisect_right(matches, child) - 1)]
                qualifications.setdefault(owners[step], []).append(child)
                continue
            scope = parent
            while True:
                if step_numbers.get(scope) == number:
                    qualifications.setdefault(owners[scope], []).append(child)
                    break
                matching_runs = {
                    run_owner
                    for first, requesting in wrapper_owners.get(scope, {}).items()
                    if (run_owner := owners.get(first)) is not None
                    and (number in run_numbers[run_owner] or number in requesting)
                }
                if matching_runs:
                    for run in matching_runs:
                        qualifications.setdefault(run, []).append(child)
                    break
                local = steps_by_scope[scope].get(number)
                nested = nested_by_scope.get((scope, number))
                if local or nested:
                    applicable = {owners[step] for step in local or ()}
                    applicable.update(nested or ())
                    if len(applicable) > 1:
                        shared_title_bytes += len(headings[child].title.encode()) * len(
                            applicable
                        )
                        check_expansion(shared_title_bytes, MAX_EXPANDED_SECTION_BYTES)
                    for run in applicable:
                        qualifications.setdefault(run, []).append(child)
                    break
                if scope == -1:
                    break
                scope = parents[scope]
    return {step: tuple(sorted(entries)) for step, entries in qualifications.items()}


def _parallel_restrictions(
    children: dict[int, list[int]], headings: dict[int, Heading]
) -> set[int]:
    # Sibling "Only on" headings name separate environments for their own procedures.
    independent = set()
    for siblings in children.values():
        environments = [index for index in siblings if headings[index].is_platform]
        if len(environments) > 1:
            independent.update(environments)
    return independent


def _subtree_boundaries(
    headings: dict[int, Heading],
    end: int,
) -> tuple[dict[int, int], dict[int, list[int]]]:
    ancestors: list[int] = []
    ends: dict[int, int] = {}
    children: dict[int, list[int]] = {}
    for index, heading in headings.items():
        level = heading.level
        while ancestors and headings[ancestors[-1]].level >= level:
            ends[ancestors.pop()] = index
        parent = ancestors[-1] if ancestors else -1
        children.setdefault(parent, []).append(index)
        ancestors.append(index)
    ends.update(dict.fromkeys(ancestors, end))
    ends[-1] = end
    return ends, children

"""Complete Markdown units and their inherited context."""

from __future__ import annotations

import hashlib
from bisect import bisect_left
from typing import TYPE_CHECKING

from . import generated_evidence as _generated_evidence
from . import markdown as _markdown
from . import section_models as _section_models
from . import section_scope as _section_scope
from .section_materialization import (
    SectionDraft,
    ancestor_scope,
    materialize_section,
    parse_section_document,
    place_preamble_checks,
)
from .section_scope import (
    HeadingScope,
    QualificationCoverage,
    branch_spans,
    independent_branches,
    inherited_scope,
    is_shared_scope_intro,
    joined_spans,
    restriction_scope,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from .section_materialization import SectionDocument

MarkdownSection = _section_models.MarkdownSection
PreparedMemory = _section_models.PreparedMemory
SectionBudget = _section_models.SectionBudget
LESSON_START = _generated_evidence.LESSON_START
LESSON_END = _generated_evidence.LESSON_END
NAV_START = _section_scope.NAV_START
NAV_END = _section_scope.NAV_END
navigation_span = _section_scope.navigation_span
parse_markdown = _markdown.parse_markdown


class _SectionTraversal:
    def __init__(self, document: SectionDocument, budget: SectionBudget) -> None:
        self.document = document
        self.source = document.source
        self.tree = document.tree
        self.budget = budget
        self.current = SectionDraft()
        self.parents: list[HeadingScope] = []
        self.sections: list[MarkdownSection] = []
        self.coverage: QualificationCoverage | None = None
        self.consumed_checks: dict[int, int] = {}
        tree = self.tree
        self.step_lines = sorted(tree.step_qualifications)
        # Later lookups need the original entries even after traversal pops them.
        self.shared_qualifications = tree.qualifications.copy()
        self.qualified_wrappers = sorted(
            index for index, entries in self.shared_qualifications.items() if entries
        )
        self.qualification_steps: dict[int, list[int]] = {}
        for step, entries in sorted(tree.step_qualifications.items()):
            for index in entries:
                self.qualification_steps.setdefault(index, []).append(step)
        self.detached_qualifications = (
            tree.file_wide_exceptions | self.qualification_steps.keys()
        )
        self.excluded_qualifications = self.detached_qualifications.copy()
        self.document_scope = [
            self._capture_scope(span) for span in tree.document_restriction_spans()
        ]
        self.restriction_scopes = {
            owner: [
                self._capture_scope(span)
                for restriction in restrictions
                for span in tree.qualification_spans(restriction)
            ]
            for owner, restrictions in tree.attached_restrictions.items()
        }
        self.attached_restrictions = set().union(*tree.attached_restrictions.values())

    def _capture_scope(self, span: tuple[int, int]) -> tuple[HeadingScope, int]:
        scope = restriction_scope(
            span,
            self.document.navigation,
            self.source.lines,
            self.source.labels_by_line,
            self.source.definitions_by_line,
        )
        return scope, span[1]

    def _append_source(self, first: int, last: int) -> None:
        navigation = self.document.navigation
        if navigation and first < navigation[1] and navigation[0] < last:
            self._append_source(first, navigation[0])
            first = navigation[1]
        if first >= last:
            return
        if self.coverage is not None:
            self.coverage.copy(first, last)
            return
        draft = self.current
        spans = draft.copied_spans
        if spans and spans[-1][1] == first:
            spans[-1] = (spans[-1][0], last)
        else:
            spans.append((first, last))
        draft.lines.extend(self.source.lines[first:last])
        self.source.collect_references(draft, first, last)

    def _append_branches(
        self,
        first: int,
        last: int,
        excluded: set[int],
        step_run: int | None = None,
    ) -> None:
        for span in branch_spans(
            (first, last), self.tree, excluded, self.qualification_steps, step_run
        ):
            self._append_source(*span)

    def _append_shared_qualifications(
        self, qualifications: Iterable[int], excluded: set[int]
    ) -> None:
        spans = joined_spans(
            [
                span
                for qualification in qualifications
                for span in self.tree.qualification_spans(qualification)
            ]
        )
        draft = self.current
        for first, last in spans:
            if draft.copied_spans and draft.copied_spans[-1][1] != first:
                draft.lines.append("\n\n")
            self._append_branches(first, last, excluded)

    def _append_step_qualifications(self, first: int, last: int) -> None:
        left = bisect_left(self.qualified_wrappers, first)
        right = bisect_left(self.qualified_wrappers, last)
        qualifications = {
            qualification
            for wrapper in self.qualified_wrappers[left:right]
            for qualification in self.shared_qualifications[wrapper]
            if qualification >= last
        }
        self._append_shared_qualifications(qualifications, self.excluded_qualifications)
        self.excluded_qualifications.update(qualifications)

    def _append_named_qualifications(self, inherited: list[HeadingScope]) -> None:
        draft = self.current
        tree = self.tree
        coverage = QualificationCoverage(
            [
                *draft.copied_spans,
                *(span for scope in inherited for span in scope.spans),
            ],
            self.step_lines,
            tree.step_qualifications,
        )
        self.coverage = coverage
        included_introductions = {
            draft.start - 1,
            *(p.start for p in self.parents if p.level),
        }
        while (qualification := coverage.next()) is not None:
            end = tree.ends[qualification]
            for first, last in tree.qualification_checks.get(qualification, ()):
                coverage.copy(first, last)
            if coverage.covers(qualification, end):
                continue
            for ancestor in tree.ancestors(qualification):
                introduction_end = tree.children[ancestor][0]
                if ancestor in included_introductions or coverage.covers(
                    ancestor, introduction_end
                ):
                    continue
                self._append_source(ancestor, introduction_end)
                included_introductions.add(ancestor)
                self._append_shared_qualifications(
                    self.shared_qualifications[ancestor], self.detached_qualifications
                )
            self._append_branches(qualification, end, tree.file_wide_exceptions)
        added = joined_spans(coverage.added)
        self.coverage = None
        for first, last in added:
            draft.lines.append("\n\n")
            self._append_source(first, last)

    def _finish(self, has_child: bool = False) -> None:
        draft = self.current
        headings = self.document.headings
        named = (
            self.tree.step_qualifications.get(draft.start - 1, ())
            if draft.level
            else ()
        )
        has_content = draft.has_introduction or bool(
            draft.level and headings[draft.start - 1].has_step_instruction
        )
        publishes_section = has_content and not has_child
        inherited = (
            inherited_scope(
                self.document_scope,
                self.parents,
                draft.copied_spans,
                self.restriction_scopes,
                draft.start - 1,
            )
            if publishes_section
            else []
        )
        if self.step_lines and (has_content or has_child):
            self._append_named_qualifications(inherited)
        markdown = (draft.header + "".join(draft.lines)).strip("\r\n")
        spans = draft.copied_spans
        if publishes_section:
            markdown, spans = place_preamble_checks(
                self.source, draft, inherited, self.tree, markdown
            )
            section = materialize_section(
                self.source,
                draft,
                self.parents,
                inherited,
                markdown,
                spans,
                self.document.required_ends,
                self.budget,
            )
            self.sections.append(section)
        self.parents.append(
            ancestor_scope(
                draft,
                headings,
                markdown,
                spans,
                named,
                bool(self.document.preamble_comment_lines),
            )
        )

    def _begin_heading(self, index: int) -> int:
        draft = self.current
        heading = self.document.headings[index]
        draft.level, draft.title, end = heading.level, heading.title, heading.end
        draft.header, draft.start = "".join(self.source.lines[index:end]), index + 1
        draft.lines.clear()
        draft.labels.clear()
        draft.definitions.clear()
        draft.copied_spans[:] = [(index, end)]
        self.source.collect_references(draft, index, end)
        draft.has_introduction = False
        return end

    def _restore_ancestors(self, index: int) -> None:
        draft = self.current
        ancestors = self.tree.ancestors(index)
        step = draft.start - 1
        self.parents[:] = [
            p for p in self.parents if not p.level or p.start in ancestors
        ]
        for ancestor in ancestors:
            if ancestor <= step:
                continue
            end = self._begin_heading(ancestor)
            if step in ancestors:
                # The complete inherited step already contains this introduction.
                self.parents.append(
                    HeadingScope(
                        draft.level,
                        draft.title,
                        ancestor,
                        "",
                        0,
                        frozenset(),
                        frozenset(),
                        (),
                    )
                )
                continue
            self._append_source(end, self.tree.children[ancestor][0])
            shared = self.shared_qualifications[ancestor]
            self._append_shared_qualifications(shared, self.tree.file_wide_exceptions)
            self.excluded_qualifications.update(shared)
            draft.has_introduction = True
            self._finish(has_child=True)

    def _advance_heading(self, index: int) -> int:
        tree = self.tree
        if index in self.excluded_qualifications or index in self.attached_restrictions:
            return tree.ends[index]
        draft = self.current
        heading = self.document.headings[index]
        parent = draft.start - 1 if draft.level else -1
        partial_subtree = (
            heading.level > draft.level
            and tree.step_ends.get(parent, index + 1) <= index
        )
        has_child = (
            heading.level > draft.level
            and index < tree.ends[parent]
            and not partial_subtree
        )
        shared = tree.qualifications.pop(parent, ()) if has_child else ()
        if not draft.has_introduction and index in tree.restrictive and index in shared:
            shared = shared[1:]
        if shared and not draft.level and not draft.has_introduction:
            shared = ()
        ordinary_topic = (
            has_child and draft.has_introduction and parent in tree.ordinary_topics
        )
        if (
            ordinary_topic
            and tree.children[parent] == [index]
            and index not in tree.children
            and not any(
                line not in self.document.empty_comment_lines
                and self.source.lines[line].strip()
                for line in range(heading.end, tree.ends[index])
            )
        ):
            return tree.ends[index]
        keep_topic = ordinary_topic and not is_shared_scope_intro(draft.lines)
        if (
            shared
            and independent_branches(tree.children[parent], shared, tree.step_ends) >= 2
        ):
            self._append_shared_qualifications(shared, tree.file_wide_exceptions)
            draft.has_introduction = True
            self.excluded_qualifications.update(shared)
            if index in self.excluded_qualifications:
                return tree.ends[index]
        elif (shared or keep_topic) and (
            len(tree.children[parent]) > 1 or index in tree.children
        ):
            self._append_branches(index, tree.ends[parent], tree.file_wide_exceptions)
            draft.has_introduction = True
            return tree.ends[parent]
        self._finish(has_child=has_child)
        if partial_subtree or tree.parents[index] > parent:
            self._restore_ancestors(index)
        end = self._begin_heading(index)
        while self.parents and self.parents[-1].level >= draft.level:
            self.parents.pop()
        if (steps_end := tree.step_ends.get(index)) is not None:
            return self._append_step(index, end, steps_end)
        return end

    def _append_step(self, index: int, end: int, steps_end: int) -> int:
        checks = self.tree.procedure_checks.get(index)
        local_end = min(steps_end, self.tree.ends[index]) if checks else steps_end
        self._append_branches(end, local_end, self.excluded_qualifications, index)
        for first, last in checks or ():
            first = max(first, local_end)
            if first >= last:
                continue
            if first != local_end:
                self.current.lines.append("\n\n")
            self._append_branches(first, last, self.excluded_qualifications, index)
            self.consumed_checks[first] = max(
                last, self.consumed_checks.get(first, first)
            )
        self._append_step_qualifications(index, local_end)
        self.current.has_introduction = True
        return local_end

    def _append_body_line(self, index: int) -> None:
        draft = self.current
        line = self.source.lines[index]
        self._append_source(index, index + 1)
        if (
            not draft.has_introduction
            and index not in self.document.empty_comment_lines
            and (draft.level or index not in self.document.preamble_comment_lines)
        ):
            draft.has_introduction = bool(line.strip())

    def _begin_preamble(self) -> int:
        if not self.tree.preamble_checks:
            return 0
        self._append_source(0, self.document.first_heading)
        for first, last in self.tree.preamble_checks.items():
            self.current.lines.append("\n\n")
            self._append_branches(first, last, self.excluded_qualifications, first)
        self.current.has_introduction = True
        return self.document.first_heading

    def _materialize_restriction_fallback(self) -> None:
        self.document_scope.clear()
        last = -1
        draft = self.current
        for first in sorted(self.tree.file_wide_exceptions):
            if first < last:
                continue
            last = self.tree.ends[first]
            self.parents.clear()
            for index in (*self.tree.ancestors(first), first):
                heading = self.document.headings[index]
                draft.level, draft.title, draft.start = (
                    heading.level,
                    heading.title,
                    index + 1,
                )
                draft.header, draft.lines = "", []
                draft.copied_spans.clear()
                draft.labels.clear()
                draft.definitions.clear()
                self._append_source(
                    index, last if index == first else self.tree.children[index][0]
                )
                draft.has_introduction = True
                self._finish(has_child=index != first)

    def run(self) -> tuple[MarkdownSection, ...]:
        index = self._begin_preamble()
        preamble_ranges = iter(self.tree.preamble_checks.items())
        preamble_range = next(preamble_ranges, None)
        navigation = self.document.navigation
        while index < len(self.source.lines):
            while preamble_range is not None and index >= preamble_range[1]:
                preamble_range = next(preamble_ranges, None)
            if preamble_range is not None and preamble_range[0] <= index:
                index = preamble_range[1]
            elif navigation and index == navigation[0]:
                index = navigation[1]
            elif index in self.consumed_checks:
                index = self.consumed_checks[index]
            elif index in self.document.headings:
                index = self._advance_heading(index)
            else:
                self._append_body_line(index)
                index += 1
        self._finish()
        if not self.sections and self.document_scope:
            self._materialize_restriction_fallback()
        return tuple(self.sections)


def section_markdown(
    path: str, data: bytes, budget: SectionBudget | None = None
) -> tuple[MarkdownSection, ...]:
    """Section UTF-8 Markdown while preserving its raw-byte digest.

    Section locations are one-based; internal spans are zero-based and
    half-open. Charge authored text and rebased delivery separately against
    the supplied budget, raising SectionBudgetExceeded if it is exhausted.
    """
    if budget is None:
        budget = SectionBudget()
    source_hash = hashlib.sha256(data).hexdigest()
    document = parse_section_document(path, source_hash, data.decode("utf-8"))
    return _SectionTraversal(document, budget).run()

"""Complete Markdown units and their inherited context."""

import hashlib
import re
from bisect import bisect_left
from collections.abc import Iterable

from . import generated_evidence as _generated_evidence
from . import section_models as _section_models
from . import section_scope as _section_scope
from .heading_tokens import procedure_tree
from .markdown import (
    ReferenceDefinition,
    markdown_lines,
    parse_markdown,
    reference_definitions,
    reference_labels,
    reference_target,
    reference_target_size,
)
from .markdown_delivery import inline_evidence_links
from .markdown_evidence import has_inline_evidence
from .section_scope import (
    HeadingScope,
    QualificationCoverage,
    branch_spans,
    covers_check_scopes,
    deduplicate_preamble,
    independent_branches,
    inherited_scope,
    is_shared_scope_intro,
    joined_spans,
    lesson_spans,
    place_shared_checks,
    render_scope_spans,
    restriction_scope,
)

MarkdownSection = _section_models.MarkdownSection
PreparedMemory = _section_models.PreparedMemory
SectionBudget = _section_models.SectionBudget
LESSON_START = _generated_evidence.LESSON_START
LESSON_END = _generated_evidence.LESSON_END
NAV_START = _section_scope.NAV_START
NAV_END = _section_scope.NAV_END
navigation_span = _section_scope.navigation_span


def _render_reference(label: str, definition: ReferenceDefinition) -> str:
    return f"[{label}]: {reference_target(definition['href'], definition['title'])}"


def section_markdown(
    path: str, data: bytes, budget: SectionBudget | None = None
) -> tuple[MarkdownSection, ...]:
    if budget is None:
        budget = SectionBudget()
    source_hash = hashlib.sha256(data).hexdigest()
    parents: list[HeadingScope] = []
    sections: list[MarkdownSection] = []
    level, title, header, start = 0, "", "", 1
    lines: list[str] = []
    has_introduction = False
    preamble_comment_lines: set[int] = set()
    labels: set[str] = set()
    definitions: set[str] = set()
    copied_spans: list[tuple[int, int]] = []
    coverage: QualificationCoverage | None = None

    def collect_references(first: int, last: int) -> None:
        if document_references:
            for line in range(first, last):
                labels.update(labels_by_line.get(line, ()))
                definitions.update(definitions_by_line.get(line, ()))

    def append_source(first: int, last: int) -> None:
        if navigation and first < navigation[1] and navigation[0] < last:
            append_source(first, navigation[0])
            first = navigation[1]
        if first >= last:
            return
        if coverage is not None:
            coverage.copy(first, last)
            return
        if copied_spans and copied_spans[-1][1] == first:
            copied_spans[-1] = (copied_spans[-1][0], last)
        else:
            copied_spans.append((first, last))
        lines.extend(source_lines[first:last])
        collect_references(first, last)

    def append_named_qualifications(inherited: list[HeadingScope]) -> None:
        nonlocal coverage
        coverage = QualificationCoverage(
            [*copied_spans, *(span for scope in inherited for span in scope.spans)],
            step_lines,
            tree.step_qualifications,
        )
        included_introductions = {start - 1, *(p.start for p in parents if p.level)}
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
                append_source(ancestor, introduction_end)
                included_introductions.add(ancestor)
                append_shared_qualifications(
                    shared_qualifications[ancestor], detached_qualifications
                )
            append_branches(qualification, end, tree.file_wide_exceptions)
        added = joined_spans(coverage.added)
        coverage = None
        for first, last in added:
            lines.append("\n\n")
            append_source(first, last)

    def finish(has_child: bool = False) -> None:
        named = tree.step_qualifications.get(start - 1, ()) if level else ()
        has_content = has_introduction or bool(
            level and headings[start - 1].has_step_instruction
        )
        inherited = (
            inherited_scope(
                document_scope, parents, copied_spans, restriction_scopes, start - 1
            )
            if has_content and not has_child
            else []
        )
        if step_lines and (has_content or has_child):
            append_named_qualifications(inherited)
        markdown = (header + "".join(lines)).strip("\r\n")
        section_spans = copied_spans
        if has_content and not has_child:
            if tree.preamble_checks and (
                preamble := next(
                    (h for h in inherited if not h.level and not h.start), None
                )
            ):
                section_spans = place_shared_checks(
                    preamble, copied_spans, tree.preamble_check_spans
                )
                if section_spans is not copied_spans:
                    markdown = render_scope_spans(section_spans, source_lines)
                    for first, last in section_spans:
                        collect_references(first, last)
                deduplicate_preamble(
                    inherited,
                    section_spans,
                    tree.preamble_check_spans,
                    source_lines,
                    labels_by_line,
                    definitions_by_line,
                )
            used = labels.union(*(h.labels for h in inherited))
            visible = definitions.union(*(h.definitions for h in inherited))
            missing = sorted(used - visible)
            budget.charge(
                256
                + len(path.encode())
                + len(markdown.encode())
                + len(title.encode())
                + sum(h.size for h in inherited)
                + 2 * max(0, len(inherited) - 1)
                + sum(reference_sizes[label] for label in missing)
                - bool(missing)
            )
            section = MarkdownSection(
                path=path,
                line=start,
                source_hash=source_hash,
                headings=tuple(h.title for h in parents if h.title)
                + ((title,) if title else ()),
                scope="\n\n".join(h.text for h in inherited),
                checks_complete=covers_check_scopes(
                    section_spans, inherited, required_ends
                ),
                markdown=markdown,
                references="\n".join(
                    _render_reference(label, document_references[label])
                    for label in missing
                ),
            )
            content = section.content
            if has_inline_evidence(content) or (document_references and "[" in content):
                delivery_size, delivery = inline_evidence_links(
                    path, content, document_references, budget.remaining
                )
                if delivery != content:
                    budget.charge(delivery_size)
                    section = section.model_copy(update={"delivery": delivery})
            sections.append(section)
        spans = tuple(section_spans)
        size = len(markdown.encode()) + len(title.encode())
        if (
            not has_introduction
            and not named
            and (level or not preamble_comment_lines or not markdown.strip())
        ):
            markdown = header.rstrip("\r\n")
            size = len(markdown.encode()) + len(title.encode())
            spans = ((start - 1, headings[start - 1].end),) if header else ()
        parents.append(
            HeadingScope(
                level,
                title,
                start - 1,
                markdown,
                size,
                frozenset(labels),
                frozenset(definitions),
                spans,
            )
        )

    text = data.decode("utf-8")
    env: dict[str, object] = {}
    blocks = parse_markdown(text, env)
    document_references = reference_definitions(env)
    reference_sizes = {
        label: len(label.encode())
        + 5
        + reference_target_size(ref["href"], ref["title"])
        for label, ref in document_references.items()
    }
    definitions_by_line: dict[int, set[str]] = {}
    for label, definition in document_references.items():
        definitions_by_line.setdefault(definition["map"][0], set()).add(label)
    labels_by_line: dict[int, set[str]] = {}
    source_lines = markdown_lines(text)
    empty_comment_lines: set[int] = set()
    navigation = navigation_span(blocks)
    procedure_blocks = blocks
    if navigation:
        blocks = [
            token
            for token in blocks
            if token.map is None or not navigation[0] <= token.map[0] < navigation[1]
        ]
    headings, tree, required_ends = procedure_tree(
        procedure_blocks, source_lines, list(lesson_spans(blocks)), navigation
    )
    step_lines = sorted(tree.step_qualifications)
    first_heading = next(iter(headings), len(source_lines))
    for token in blocks:
        if (
            document_references
            and token.type == "inline"
            and token.map is not None
            and (used := set(reference_labels(token)))
        ):
            labels_by_line.setdefault(token.map[0], set()).update(used)
        if token.map is None or token.level != 0:
            continue
        first, last = token.map
        if token.type == "html_block":
            if re.fullmatch(r"<!--\s*-->\s*", token.content):
                empty_comment_lines.update(range(first, last))
            elif first < first_heading and re.fullmatch(
                r"\s*(?:<!--(?>.*?-->)\s*)+", token.content, re.DOTALL
            ):
                preamble_comment_lines.update(range(first, last))
    shared_qualifications = tree.qualifications.copy()
    qualified_wrappers = sorted(
        index for index, entries in shared_qualifications.items() if entries
    )
    qualification_steps: dict[int, list[int]] = {}
    for step, entries in sorted(tree.step_qualifications.items()):
        for index in entries:
            qualification_steps.setdefault(index, []).append(step)
    detached_qualifications = tree.file_wide_exceptions | qualification_steps.keys()
    excluded_qualifications = detached_qualifications.copy()

    def capture_scope(span: tuple[int, int]) -> tuple[HeadingScope, int]:
        scope = restriction_scope(
            span, navigation, source_lines, labels_by_line, definitions_by_line
        )
        return scope, span[1]

    document_scope = [capture_scope(span) for span in tree.document_restriction_spans()]
    restriction_scopes = {
        owner: [
            capture_scope(span)
            for restriction in restrictions
            for span in tree.qualification_spans(restriction)
        ]
        for owner, restrictions in tree.attached_restrictions.items()
    }
    attached_restrictions = set().union(*tree.attached_restrictions.values())

    def append_branches(
        first: int,
        last: int,
        excluded: set[int],
        step_run: int | None = None,
    ) -> None:
        for span in branch_spans(
            (first, last), tree, excluded, qualification_steps, step_run
        ):
            append_source(*span)

    def append_shared_qualifications(
        qualifications: Iterable[int], excluded: set[int]
    ) -> None:
        spans = joined_spans(
            [
                span
                for qualification in qualifications
                for span in tree.qualification_spans(qualification)
            ]
        )
        for first, last in spans:
            if copied_spans and copied_spans[-1][1] != first:
                lines.append("\n\n")
            append_branches(first, last, excluded)

    def append_step_qualifications(first: int, last: int) -> None:
        left = bisect_left(qualified_wrappers, first)
        right = bisect_left(qualified_wrappers, last)
        qualifications = {
            qualification
            for wrapper in qualified_wrappers[left:right]
            for qualification in shared_qualifications[wrapper]
            if qualification >= last
        }
        append_shared_qualifications(qualifications, excluded_qualifications)
        excluded_qualifications.update(qualifications)

    def begin_heading(index: int) -> int:
        nonlocal level, title, header, start, has_introduction
        heading = headings[index]
        level, title, end = heading.level, heading.title, heading.end
        header, start = "".join(source_lines[index:end]), index + 1
        lines.clear()
        labels.clear()
        definitions.clear()
        copied_spans[:] = [(index, end)]
        collect_references(index, end)
        has_introduction = False
        return end

    def restore_ancestors(index: int) -> None:
        nonlocal has_introduction
        ancestors = tree.ancestors(index)
        step = start - 1
        parents[:] = [p for p in parents if not p.level or p.start in ancestors]
        for ancestor in ancestors:
            if ancestor <= step:
                continue
            end = begin_heading(ancestor)
            if step in ancestors:
                # The complete inherited step already contains this introduction.
                parents.append(
                    HeadingScope(
                        level, title, ancestor, "", 0, frozenset(), frozenset(), ()
                    )
                )
            else:
                append_source(end, tree.children[ancestor][0])
                shared = shared_qualifications[ancestor]
                append_shared_qualifications(shared, tree.file_wide_exceptions)
                excluded_qualifications.update(shared)
                has_introduction = True
                finish(has_child=True)

    index = 0
    if tree.preamble_checks:
        append_source(0, first_heading)
        for first, last in tree.preamble_checks.items():
            lines.append("\n\n")
            append_branches(first, last, excluded_qualifications, first)
        has_introduction = True
        index = first_heading
    preamble_ranges = iter(tree.preamble_checks.items())
    preamble_range = next(preamble_ranges, None)
    consumed_checks: dict[int, int] = {}
    while index < len(source_lines):
        while preamble_range is not None and index >= preamble_range[1]:
            preamble_range = next(preamble_ranges, None)
        if preamble_range is not None and preamble_range[0] <= index:
            index = preamble_range[1]
        elif navigation and index == navigation[0]:
            index = navigation[1]
        elif index in consumed_checks:
            index = consumed_checks[index]
        elif index in headings:
            if index in excluded_qualifications or index in attached_restrictions:
                index = tree.ends[index]
                continue
            heading = headings[index]
            parent = start - 1 if level else -1
            partial_subtree = (
                heading.level > level and tree.step_ends.get(parent, index + 1) <= index
            )
            has_child = (
                heading.level > level
                and index < tree.ends[parent]
                and not partial_subtree
            )
            shared = tree.qualifications.pop(parent, ()) if has_child else ()
            if not has_introduction and index in tree.restrictive and index in shared:
                shared = shared[1:]
            if shared and not level and not has_introduction:
                shared = ()
            ordinary_topic = (
                has_child and has_introduction and parent in tree.ordinary_topics
            )
            if (
                ordinary_topic
                and tree.children[parent] == [index]
                and index not in tree.children
                and not any(
                    line not in empty_comment_lines and source_lines[line].strip()
                    for line in range(heading.end, tree.ends[index])
                )
            ):
                index = tree.ends[index]
                continue
            keep_topic = ordinary_topic and not is_shared_scope_intro(lines)
            if (
                shared
                and independent_branches(tree.children[parent], shared, tree.step_ends)
                >= 2
            ):
                append_shared_qualifications(shared, tree.file_wide_exceptions)
                has_introduction = True
                excluded_qualifications.update(shared)
                if index in excluded_qualifications:
                    index = tree.ends[index]
                    continue
            elif (shared or keep_topic) and (
                len(tree.children[parent]) > 1 or index in tree.children
            ):
                append_branches(index, tree.ends[parent], tree.file_wide_exceptions)
                has_introduction = True
                index = tree.ends[parent]
                continue
            finish(has_child=has_child)
            if partial_subtree or tree.parents[index] > parent:
                restore_ancestors(index)
            end = begin_heading(index)
            while parents and parents[-1].level >= level:
                parents.pop()
            if (steps_end := tree.step_ends.get(index)) is not None:
                checks = tree.procedure_checks.get(index)
                local_end = min(steps_end, tree.ends[index]) if checks else steps_end
                append_branches(end, local_end, excluded_qualifications, index)
                if checks:
                    for first, last in checks:
                        first = max(first, local_end)
                        if first < last:
                            if first != local_end:
                                lines.append("\n\n")
                            append_branches(first, last, excluded_qualifications, index)
                            consumed_checks[first] = max(
                                last, consumed_checks.get(first, first)
                            )
                append_step_qualifications(index, local_end)
                has_introduction = True
                index = local_end
            else:
                index = end
        else:
            line = source_lines[index]
            append_source(index, index + 1)
            if (
                not has_introduction
                and index not in empty_comment_lines
                and (level or index not in preamble_comment_lines)
            ):
                has_introduction = bool(line.strip())
            index += 1
    finish()
    if not sections and document_scope:
        document_scope.clear()
        last = -1
        for first in sorted(tree.file_wide_exceptions):
            if first < last:
                continue
            last = tree.ends[first]
            parents.clear()
            for index in (*tree.ancestors(first), first):
                level, title, start = (
                    headings[index].level,
                    headings[index].title,
                    index + 1,
                )
                header, lines = "", []
                copied_spans.clear()
                labels.clear()
                definitions.clear()
                append_source(
                    index, last if index == first else tree.children[index][0]
                )
                has_introduction = True
                finish(has_child=index != first)
    return tuple(sections)

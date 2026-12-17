"""Screen standalone appends without changing existing section or link meaning."""

from dataclasses import dataclass

from crewplane.core.memory.learning import Proposal
from crewplane.core.memory.lesson_matcher import has_standalone_scope
from crewplane.core.memory.markdown import (
    SectionBudgetExceeded,
    markdown_lines,
    parse_markdown,
    reference_bindings,
)
from crewplane.core.memory.project import MEMORY_TITLE
from crewplane.core.memory.section_models import section_contents
from crewplane.core.memory.sections import (
    MarkdownSection,
    SectionBudget,
    section_markdown,
)

from .publication_io import CapacityExceeded, UnsafeAppend
from .snapshot import SOURCE_LIMIT


def _preserves_reference_bindings(
    original: bytes, data: bytes, appended: tuple[str, ...], first_new_line: int
) -> bool:
    if b"[" not in data:
        return True
    expected = list(reference_bindings(original.decode("utf-8-sig")))
    offset = first_new_line - 1
    for lesson in appended:
        expected.extend(reference_bindings(lesson, offset))
        offset += len(markdown_lines(lesson + "\n\n"))
    return expected == list(reference_bindings(data.decode("utf-8-sig")))


def _append_prefix(original: bytes) -> bytes:
    if not original or original.endswith(b"\n\n"):
        return original
    return original + (b"\n" if original.endswith(b"\n") else b"\n\n")


@dataclass(frozen=True)
class AppendTarget:
    path: str
    before: bytes
    prefix: bytes
    first_new_line: int

    def payload(self, lessons: tuple[str, ...]) -> bytes:
        return self.prefix + ("\n\n".join(lessons) + "\n").encode()


def _canonical_append_container(data: bytes) -> bool:
    """Do not append past non-bullet advice whose scope would become invisible."""
    blocks = parse_markdown(data.decode("utf-8-sig"))
    first = True
    for index, token in enumerate(blocks):
        if token.level != 0 or token.nesting == -1:
            continue
        if token.type not in {"bullet_list_open", "ordered_list_open"} and not (
            first
            and token.type == "heading_open"
            and token.tag == "h1"
            and blocks[index + 1].content.casefold() == MEMORY_TITLE.casefold()
        ):
            return False
        first = False
    return True


def _preserves_sections(
    previous: tuple[MarkdownSection, ...],
    staged: tuple[MarkdownSection, ...],
    lessons: tuple[str, ...],
    first_new_line: int,
) -> bool:
    existing = tuple(section for section in staged if section.line < first_new_line)
    appended = staged[len(existing) :]
    return (
        section_contents(previous) == section_contents(existing)
        and tuple(section.markdown for section in appended) == lessons
        and all(
            section.checks_complete and has_standalone_scope(section)
            for section in appended
        )
    )


def screen_append(
    path: str,
    original: bytes,
    previous: tuple[MarkdownSection, ...],
    proposals: tuple[Proposal, ...],
) -> tuple[bytes, tuple[MarkdownSection, ...]]:
    """Check the whole file, including bindings shared between newly added lessons."""
    prefix = _append_prefix(original)
    target = AppendTarget(path, original, prefix, len(prefix.splitlines()) + 1)
    lessons = tuple(proposal.markdown for proposal in proposals)
    data = target.payload(lessons)
    if len(data) > SOURCE_LIMIT:
        raise CapacityExceeded("The append exceeds the source limit.")
    try:
        parsed = section_markdown(target.path, data, SectionBudget())
        if (
            _canonical_append_container(target.before)
            and _preserves_sections(previous, parsed, lessons, target.first_new_line)
            and _preserves_reference_bindings(
                target.before, data, lessons, target.first_new_line
            )
            and all(
                section.checks_complete
                for lesson in lessons
                for section in section_markdown(target.path, lesson.encode())
            )
        ):
            return data, parsed
    except SectionBudgetExceeded as error:
        raise CapacityExceeded(str(error)) from error
    except ValueError as error:
        raise UnsafeAppend("The staged Markdown could not be sectioned.") from error
    raise UnsafeAppend(
        "The append changes lesson boundaries, checks, scope or references."
    )

"""Verify the Markdown and evidence bindings of an observed lesson append."""

from pathlib import PurePosixPath

from crewplane.core.memory.learning import LearningOutcome, has_standalone_scope
from crewplane.core.memory.markdown import (
    MAX_EXPANDED_SECTION_BYTES,
    ReferenceDefinition,
    parse_markdown,
    reference_definitions,
)
from crewplane.core.memory.markdown_delivery import inline_evidence_links
from crewplane.core.memory.markdown_evidence import (
    has_inline_evidence,
    validate_html_evidence_relocation,
)
from crewplane.core.memory.sections import MarkdownSection

from .snapshot import SourceFile


def _same_append_evidence(
    original_path: str,
    current_path: str,
    markdown: str,
    observed_references: dict[str, ReferenceDefinition],
) -> bool:
    relocated_html = "<" in markdown and original_path != current_path
    if not relocated_html and "[" not in markdown and not has_inline_evidence(markdown):
        return True
    expected_env: dict[str, object] = {}
    try:
        blocks = parse_markdown(markdown, expected_env)
        if relocated_html:
            directory_changed = (
                PurePosixPath(original_path).parent
                != PurePosixPath(current_path).parent
            )
            validate_html_evidence_relocation(blocks, directory_changed)
        _, expected = inline_evidence_links(
            original_path,
            markdown,
            reference_definitions(expected_env),
            MAX_EXPANDED_SECTION_BYTES,
        )
        _, observed = inline_evidence_links(
            current_path, markdown, observed_references, MAX_EXPANDED_SECTION_BYTES
        )
        return expected == observed
    except ValueError:
        return False


def verified_append_lessons(
    outcome: LearningOutcome,
    original_path: str,
    current_sections: tuple[MarkdownSection, ...],
    file: SourceFile | None,
) -> set[str]:
    """Return appended proposal IDs with verified standalone Markdown and evidence."""
    if not current_sections or file is None:
        return set()
    env: dict[str, object] = {}
    try:
        parse_markdown(file.data.decode(), env)
    except ValueError:
        return set()
    references = reference_definitions(env)
    current = {
        section.markdown
        for section in current_sections
        if has_standalone_scope(section)
    }
    return {
        p.proposal_id
        for p in outcome.proposals
        if p.disposition in {"pending", "saved"}
        and p.markdown in current
        and _same_append_evidence(original_path, file.path, p.markdown, references)
    }

"""Splice exact section revisions while preserving all surrounding bytes and scope."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import TYPE_CHECKING

from crewplane.architecture.safe_file_reads import read_contained_bytes
from crewplane.core.memory.lesson_comparison import revision_digest
from crewplane.core.memory.markdown import markdown_lines, reference_bindings
from crewplane.core.memory.project import MEMORY_ROOT
from crewplane.core.memory.sections import section_markdown

from .snapshot import markdown_encoding
from .work import SOURCE_BYTE_LIMIT

if TYPE_CHECKING:
    from crewplane.core.memory.learning import LearningOutcome, Proposal
    from crewplane.core.memory.sections import MarkdownSection

    from .permissions import Permission
    from .snapshot import SourceSnapshot


def authorize_updates(
    outcome: LearningOutcome, permissions: dict[str, Permission]
) -> LearningOutcome:
    """Bind updates to the issuance observed before asking the extractor."""
    proposals = []
    for proposal in outcome.proposals:
        if proposal.target is not None and proposal.disposition == "pending":
            entry = permissions.get(proposal.target.section_id)
            proposal = (
                proposal.model_copy(update={"permission_id": entry.issuance_id})
                if entry is not None
                else proposal.unsaved("replacement_permission_unavailable")
            )
        proposals.append(proposal)
    return outcome.model_copy(update={"proposals": tuple(proposals)})


def verify_update(
    snapshot: SourceSnapshot, proposal: Proposal, permissions: dict[str, Permission]
) -> MarkdownSection:
    """Return the exact section after verifying permission, destination and evidence.

    Re-read the cited evidence file only after the target revision, permission
    ID and destination match. Raise ValueError if verification fails and
    propagate OSError if the evidence file cannot be read.
    """
    target = proposal.target
    if target is None or proposal.permission_id is None:
        raise ValueError("Replacement permission is unavailable.")
    section = snapshot.lesson_matcher.find_exact_revision(target)
    entry = permissions.get(target.section_id)
    if section is None or entry is None or entry.issuance_id != proposal.permission_id:
        raise ValueError("Replacement target or permission changed.")
    if (
        Path(proposal.intended_path)
        != snapshot.project_root / MEMORY_ROOT / target.path
    ):
        raise ValueError("Replacement destination does not match its target.")
    verify_evidence(snapshot, proposal)
    return section


def verify_evidence(snapshot: SourceSnapshot, proposal: Proposal) -> None:
    """Verify the evidence ID and contiguous quote for this target.

    Re-read the cited file under the project root and check its digest and
    eligible byte-bound passage. Return None on success. Raise ValueError for invalid
    or changed evidence or a missing target, and propagate read errors (OSError).
    """
    if proposal.target is None:
        raise ValueError("Replacement requires a target.")
    authority = proposal.comparison.authority(
        proposal.target.section_id, proposal.evidence
    )
    for locator, digest in (
        (authority.source_locator, authority.source_sha256),
        (authority.normalized_locator, authority.normalized_sha256),
    ):
        if locator is None:
            continue
        source = Path(locator)
        if source.is_absolute():
            source = source.relative_to(snapshot.project_root)
        data = read_contained_bytes(
            snapshot.project_root, source.as_posix(), SOURCE_BYTE_LIMIT
        )
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("Replacement authority source changed.")
        if locator == authority.source_locator and not authority.contains_passage(
            data.decode(), proposal.comparison.authority_quote
        ):
            raise ValueError("Replacement approval is outside its eligible passage.")


def replace_sections(
    path: str,
    original: bytes,
    before: tuple[MarkdownSection, ...],
    changes: dict[int, Proposal],
) -> tuple[bytes, tuple[MarkdownSection, ...]]:
    """Apply disjoint baseline spans together. Only the combined file must fit."""
    encoding = markdown_encoding(original)
    text = original.decode(encoding)
    revised, expected = _splice_sections(text, before, changes)
    data = revised.encode(encoding)
    after = section_markdown(path, data)
    _validate_sections(before, after, expected)
    if _outside_bindings(text, before, changes) != _outside_bindings(
        revised, after, changes
    ):
        raise ValueError("Replacement would change unrelated reference bindings.")
    return data, after


def _splice_sections(
    text: str,
    before: tuple[MarkdownSection, ...],
    changes: dict[int, Proposal],
) -> tuple[str, dict[int, str]]:
    """Work backwards so each remaining span still indexes the original lines."""
    lines = markdown_lines(text)
    expected = {}
    boundary = len(lines)
    for index in sorted(changes, reverse=True):
        target = before[index]
        start, stop = _section_span(target)
        if (
            stop > boundary
            or "".join(lines[start:stop]).rstrip("\r\n") != target.markdown
        ):
            raise ValueError("The exact replacement spans must be disjoint.")
        boundary = start
        ending = _line_ending(lines[start])
        body = changes[index].markdown.replace("\r\n", "\n").replace("\n", ending)
        expected[index] = body.rstrip("\r\n")
        if lines[stop - 1].endswith(("\n", "\r")):
            body += ending
        lines[start:stop] = [body]
    return "".join(lines), expected


def _section_span(section: MarkdownSection) -> tuple[int, int]:
    """Convert one-based inclusive Markdown lines to a zero-based half-open span."""
    return section.line - 1, section.end_line


def _line_ending(line: str) -> str:
    if line.endswith("\r\n"):
        return "\r\n"
    if line.endswith("\r"):
        return "\r"
    return "\n"


def _validate_sections(
    before: tuple[MarkdownSection, ...],
    after: tuple[MarkdownSection, ...],
    expected: dict[int, str],
) -> None:
    if len(before) != len(after):
        raise ValueError("Replacement would change section boundaries.")
    for index, (previous, current) in enumerate(zip(before, after, strict=True)):
        if index not in expected:
            if revision_digest(previous) != revision_digest(current):
                raise ValueError("Replacement would change unrelated guidance.")
            continue
        if (
            current.markdown != expected[index]
            or previous.scope != current.scope
            or previous.headings != current.headings
            or previous.references != current.references
            or not current.checks_complete
        ):
            raise ValueError(
                "Replacement would change lesson boundaries, scope or references."
            )


def _outside_bindings(
    text: str, sections: tuple[MarkdownSection, ...], changes: dict[int, Proposal]
) -> list[tuple[int, str, str, str]]:
    spans = [_section_span(sections[index]) for index in changes]
    bindings = []
    for line, label, href, title in reference_bindings(text):
        if any(start <= line < stop for start, stop in spans):
            continue
        shift = sum(stop - start for start, stop in spans if stop <= line)
        bindings.append((line - shift, label, href, title))
    return bindings

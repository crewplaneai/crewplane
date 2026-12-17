"""Splice exact section revisions while preserving all surrounding bytes and scope."""

import hashlib
from pathlib import Path

from crewplane.architecture.safe_file_reads import read_contained_bytes
from crewplane.core.memory.learning import LearningOutcome, Proposal
from crewplane.core.memory.lesson_comparison import revision_digest
from crewplane.core.memory.markdown import markdown_lines, reference_bindings
from crewplane.core.memory.project import MEMORY_ROOT
from crewplane.core.memory.sections import MarkdownSection, section_markdown

from .permissions import Permission
from .reports import REPORT_LIMIT
from .snapshot import SourceSnapshot, markdown_encoding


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
    if proposal.target is None:
        raise ValueError("Replacement requires a target.")
    authority = proposal.comparison.replacement_evidence(
        proposal.target.section_id, proposal.evidence
    )
    source = Path(authority.source_locator)
    if source.is_absolute():
        source = source.relative_to(snapshot.project_root)
    data = read_contained_bytes(snapshot.project_root, source.as_posix(), REPORT_LIMIT)
    if (
        hashlib.sha256(data).hexdigest() != authority.source_sha256
        or authority.excerpt not in data.decode()
    ):
        raise ValueError("Replacement authority source changed.")


def replace_sections(
    path: str,
    original: bytes,
    before: tuple[MarkdownSection, ...],
    changes: dict[int, Proposal],
) -> tuple[bytes, tuple[MarkdownSection, ...]]:
    """Apply disjoint baseline spans together. Only the combined file must fit."""
    encoding = markdown_encoding(original)
    text = original.decode(encoding)
    lines = markdown_lines(text)
    expected = {}
    boundary = len(lines)
    for index in sorted(changes, reverse=True):
        target = before[index]
        start = target.line - 1
        last = start + len(markdown_lines(target.markdown))
        if (
            last > boundary
            or "".join(lines[start:last]).rstrip("\r\n") != target.markdown
        ):
            raise ValueError("The exact replacement spans must be disjoint.")
        boundary = start
        ending = (
            "\r\n"
            if lines[start].endswith("\r\n")
            else "\r"
            if lines[start].endswith("\r")
            else "\n"
        )
        body = changes[index].markdown.replace("\r\n", "\n").replace("\n", ending)
        expected[index] = body.rstrip("\r\n")
        if lines[last - 1].endswith(("\n", "\r")):
            body += ending
        lines[start:last] = [body]

    revised = "".join(lines)
    data = revised.encode(encoding)
    after = section_markdown(path, data)
    if len(before) != len(after):
        raise ValueError("Replacement would change section boundaries.")
    for index, (previous, current) in enumerate(zip(before, after, strict=True)):
        if index in changes:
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
        elif revision_digest(previous) != revision_digest(current):
            raise ValueError("Replacement would change unrelated guidance.")
    if _outside_bindings(text, before, changes) != _outside_bindings(
        revised, after, changes
    ):
        raise ValueError("Replacement would change unrelated reference bindings.")
    return data, after


def _outside_bindings(
    text: str, sections: tuple[MarkdownSection, ...], changes: dict[int, Proposal]
) -> list[tuple[int, str, str, str]]:
    spans = [sections[index] for index in changes]
    bindings = []
    for line, label, href, title in reference_bindings(text):
        if any(s.line <= line + 1 <= s.end_line for s in spans):
            continue
        shift = sum(s.end_line - s.line + 1 for s in spans if s.end_line <= line)
        bindings.append((line - shift, label, href, title))
    return bindings

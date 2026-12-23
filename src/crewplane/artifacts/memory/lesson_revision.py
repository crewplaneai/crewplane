"""Render a single file revision for a group of lesson proposals."""

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from crewplane.core.memory.learning import Proposal
from crewplane.core.memory.lesson_comparison import PreparedWrite
from crewplane.core.memory.models import digest_payload
from crewplane.core.memory.project import MEMORY_ROOT
from crewplane.core.memory.sections import MarkdownSection

from . import lesson_append
from .lesson_update import replace_sections
from .publication_io import UnsafeAppend
from .publication_journal import Operation
from .snapshot import SourceSnapshot


@dataclass(frozen=True)
class FileRevision:
    """A journal operation with its rendered bytes and proposal section positions."""

    operation: Operation
    data: bytes
    sections: tuple[MarkdownSection, ...]
    positions: dict[str, int]

    @property
    def fingerprint(self) -> PreparedWrite:
        """Identify the exact write to recheck under the writer lock."""
        op = self.operation
        return PreparedWrite(
            path=op.path, before=op.before, after=op.after, proposal_ids=op.proposals
        )


def _validated_additions(
    group: tuple[Proposal, ...], destination: Path
) -> tuple[Proposal, ...]:
    additions = tuple(p for p in group if p.operation == "add")
    if any(Path(p.intended_path) != destination for p in additions):
        raise UnsafeAppend("The addition does not target the memory root.")
    return additions


def _render_replacements(
    baseline: SourceSnapshot, path: str, data: bytes, group: tuple[Proposal, ...]
) -> tuple[bytes, tuple[MarkdownSection, ...], dict[str, int]]:
    sections = baseline.sections_by_path.get(path, ())
    positions = {s.identity: i for i, s in enumerate(sections)}
    updates = {positions[p.target.section_id]: p for p in group if p.target}
    if updates:
        data, sections = replace_sections(path, data, sections, updates)
    indexes = {p.proposal_id: i for i, p in updates.items()}
    return data, sections, indexes


def render_revision(
    baseline: SourceSnapshot, path: str, group: tuple[Proposal, ...]
) -> FileRevision:
    """Apply replacements before additions and fingerprint the combined revision."""
    original = next((f for f in baseline.files if f.path == path), None)
    data, sections, indexes = _render_replacements(
        baseline, path, original.data if original else b"", group
    )
    stage: Literal["update", "append"] = "update" if indexes else "append"
    additions = _validated_additions(group, baseline.project_root / MEMORY_ROOT / path)
    if additions:
        indexes.update(
            (p.proposal_id, i) for i, p in enumerate(additions, len(sections))
        )
        data, sections = lesson_append.screen_append(path, data, sections, additions)
    operation = Operation(
        path=path,
        before=original.sha256 if original else None,
        after=hashlib.sha256(data).hexdigest(),
        proposals=tuple(p.proposal_id for p in group),
        stage=stage,
        section_digests={
            key: digest_payload(sections[i].content) for key, i in indexes.items()
        },
    )
    return FileRevision(operation, data, sections, indexes)

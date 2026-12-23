"""Prepare and validate topic moves, their journal evidence and permission transfers."""

import hashlib
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from typing import Literal

from crewplane.core.memory.learning import LearningOutcome, Proposal
from crewplane.core.memory.lesson_comparison import revision_digest
from crewplane.core.memory.models import digest_payload
from crewplane.core.memory.project import MEMORY_ROOT
from crewplane.core.memory.sections import MarkdownSection

from .organizer_links import FindMovedTarget, rewrite_links
from .organizer_plan import Move, plan_move
from .permissions import Permission
from .publication_io import validate_corpus
from .publication_journal import Operation, WriteJournal
from .publication_locations import PublicationLocations, duplicate_path
from .snapshot import SourceSnapshot

type Revision = tuple[str, str]
type _SectionInventory = dict[str, tuple[MarkdownSection, ...]]
type _MovedSections = tuple[tuple[MarkdownSection, MarkdownSection], ...]


@dataclass(frozen=True)
class PreparedMove:
    """Ordered publication operations and the validated sections they produce.

    Each pair links an original section to its destination revision in append
    order, so journal evidence and permission transfers use the same mapping.
    """

    replacements: dict[str, bytes]
    operations: tuple[Operation, ...]
    sections: _SectionInventory
    moved_proposal_ids: tuple[str, ...]
    rewrites: dict[Revision, str]
    pairs: _MovedSections

    def confirmed_outcome(
        self, snapshot: SourceSnapshot, outcome: LearningOutcome, move: Move
    ) -> LearningOutcome:
        """Verify proposal locations against the move after successful readback."""
        memory_root = snapshot.project_root / MEMORY_ROOT
        destination = memory_root / move.destination
        locations = PublicationLocations(
            memory_root,
            self.sections,
            relocations={move.source: move.destination},
            operations=self.operations,
            aliases=snapshot.root_aliases,
            rewrites=self.rewrites,
            resolve_alias=snapshot.link_target_uri,
        )
        proposals = tuple(
            _relocate_proposal(p, destination)
            if p.proposal_id in self.moved_proposal_ids
            else p
            for p in outcome.proposals
        )
        updated = outcome.model_copy(
            update={"organization_status": "succeeded", "proposals": proposals}
        )
        return locations.verify_outcome(updated)


def _relocate_proposal(proposal: Proposal, destination: Path) -> Proposal:
    paths = (str(destination),)
    return proposal.model_copy(
        update={"actual_paths": paths, "last_confirmed_paths": paths}
    )


def _rewritten_sections(
    path: str,
    previous: tuple[MarkdownSection, ...],
    current: tuple[MarkdownSection, ...],
    removed: set[int],
    find_moved: FindMovedTarget,
) -> dict[tuple[str, str], str]:
    before = Counter(section.content for section in previous)
    after = Counter(section.content for section in current)
    rewrites = {}
    # Removal preserves section order and copies append after existing sections.
    retained = (section for section in previous if section.line not in removed)
    for original, final in zip(retained, current, strict=False):
        content = original.content
        if (
            content == final.content
            or before[content] != 1
            or after[final.content] != 1
        ):
            continue
        try:
            rewritten = rewrite_links(content, path, path, find_moved)
        except ValueError:
            continue
        if rewritten == final.content:
            rewrites[path, digest_payload(content)] = digest_payload(rewritten)
    return rewrites


def _move_link_rewrites(
    move: Move,
    before: _SectionInventory,
    after: _SectionInventory,
    find_moved: FindMovedTarget,
) -> dict[Revision, str]:
    removed = {section.line for section in move.sections}
    rewrites: dict[Revision, str] = {}
    for path, previous in before.items():
        current = after[path]
        if previous == current:
            continue
        removed_lines = removed if path == move.source else set()
        rewrites.update(
            _rewritten_sections(path, previous, current, removed_lines, find_moved)
        )
    return rewrites


def _duplicate_digest(
    snapshot: SourceSnapshot, proposal: Proposal, sections: tuple[MarkdownSection, ...]
) -> str | None:
    if proposal.equivalent_section_digest is not None:
        return proposal.equivalent_section_digest
    matcher = snapshot.matcher_for(sections)
    matches = matcher.find_matching_advice(proposal.source_path, proposal.markdown)
    return digest_payload(matches[0].content) if len(matches) == 1 else None


def _repaired_lesson_digests(
    snapshot: SourceSnapshot,
    outcome: LearningOutcome,
    before: _SectionInventory,
    after: _SectionInventory,
    rewrites: dict[Revision, str],
    published_digests: dict[tuple[str, str], str],
) -> dict[str, dict[str, str]]:
    repairs: dict[str, dict[str, str]] = defaultdict(dict)
    for (published_path, proposal_id), published_digest in published_digests.items():
        if new_digest := rewrites.get((published_path, published_digest)):
            repairs[published_path][proposal_id] = new_digest
    memory_root = snapshot.project_root / MEMORY_ROOT
    for proposal in outcome.proposals:
        path = duplicate_path(proposal, memory_root)
        if path is None or before.get(path) == after.get(path):
            continue
        original_digest = _duplicate_digest(snapshot, proposal, before.get(path, ()))
        if original_digest is None:
            continue
        if digest := rewrites.get((path, original_digest)):
            repairs[path][proposal.proposal_id] = digest
    return repairs


def _moved_lesson_evidence(
    pairs: _MovedSections,
    current_proposals: dict[str, str],
) -> tuple[dict[str, str], dict[str, str]]:
    current_ids = {digest: key for key, digest in current_proposals.items()}
    copied = {}
    removed = {}
    for original, revised in pairs:
        digest = digest_payload(original.content)
        # Earlier lessons have no proposal in this run. Pair their copy and removal
        # using the current source section, without consulting another run.
        key = current_ids.get(digest, original.identity)
        removed[key] = digest
        copied[key] = digest_payload(revised.content)
    return copied, removed


def _move_operations(
    move: Move,
    replacements: dict[str, bytes],
    manifest: dict[str, str],
    proposal_ids: tuple[str, ...],
) -> tuple[Operation, ...]:
    ordered_paths: list[tuple[str, Literal["copy", "links", "remove"]]] = [
        (move.destination, "copy")
    ]
    ordered_paths.extend(
        (path, "links")
        for path in replacements
        if path not in {move.destination, move.source}
    )
    ordered_paths.append((move.source, "remove"))
    operations = []
    for path, stage in ordered_paths:
        before = manifest.get(path)
        after = hashlib.sha256(replacements[path]).hexdigest()
        if before == after:
            continue
        operations.append(
            Operation(
                path=path,
                before=before,
                after=after,
                proposals=proposal_ids,
                stage=stage,
            )
        )
    return tuple(operations)


def _validate_intermediate_corpora(
    snapshot: SourceSnapshot,
    original_sections: _SectionInventory,
    proposed_sections: _SectionInventory,
    replacements: dict[str, bytes],
    operations: tuple[Operation, ...],
) -> _SectionInventory:
    files = {file.path: file.data for file in snapshot.files}
    parsed = original_sections.copy()
    for operation in operations:
        path = operation.path
        files[path] = replacements[path]
        parsed.pop(path, None)
        if path in proposed_sections:
            parsed[path] = proposed_sections[path]
        validate_corpus(files, parsed)
    return parsed


def _published_digests(
    snapshot: SourceSnapshot, outcome: LearningOutcome, journal: WriteJournal
) -> dict[tuple[str, str], str]:
    memory_root = snapshot.project_root / MEMORY_ROOT
    saved = {p.proposal_id: p for p in outcome.proposals if p.disposition == "saved"}
    return {
        (op.path, key): digest
        for op in journal.operations
        for key, digest in op.section_digests.items()
        if key in saved and str(memory_root / op.path) in saved[key].actual_paths
    }


def _moved_proposals(
    move: Move, published_digests: dict[tuple[str, str], str]
) -> dict[str, str]:
    moved_digests = {digest_payload(section.content) for section in move.sections}
    return {
        key: digest
        for (path, key), digest in published_digests.items()
        if path == move.source and digest in moved_digests
    }


def _record_evidence(
    operations: tuple[Operation, ...],
    repairs: dict[str, dict[str, str]],
    pairs: _MovedSections,
    moved_proposals: dict[str, str],
) -> tuple[Operation, ...]:
    copied_digests, removed_lessons = _moved_lesson_evidence(pairs, moved_proposals)
    return tuple(
        op.model_copy(
            update={
                "repaired_lessons": repairs.get(op.path, {}),
                "copied_lessons": copied_digests if op.stage == "copy" else {},
                "removed_lessons": removed_lessons if op.stage == "remove" else {},
            }
        )
        for op in operations
    )


def prepare_move(
    snapshot: SourceSnapshot,
    outcome: LearningOutcome,
    move: Move,
    journal: WriteJournal,
) -> PreparedMove:
    """Validate each publication stage and pair moved sections in append order."""
    published = _published_digests(snapshot, outcome, journal)
    before = snapshot.sections_by_path
    proposed: _SectionInventory = {}
    replacements, find_moved = plan_move(snapshot, move, before, proposed)
    moved = _moved_proposals(move, published)
    proposal_ids = tuple(moved)
    operations = _move_operations(
        move, replacements, dict(snapshot.manifest), proposal_ids
    )
    parsed = _validate_intermediate_corpora(
        snapshot, before, proposed, replacements, operations
    )
    rewrites = _move_link_rewrites(move, before, parsed, find_moved)
    repairs = _repaired_lesson_digests(
        snapshot, outcome, before, parsed, rewrites, published
    )
    appended = parsed[move.destination][-len(move.sections) :]
    pairs = tuple(zip(move.sections, appended, strict=True))
    return PreparedMove(
        replacements,
        _record_evidence(operations, repairs, pairs, moved),
        parsed,
        proposal_ids,
        rewrites,
        pairs,
    )


def _retained_revision(
    path: str,
    original: MarkdownSection,
    retained: Iterator[MarkdownSection],
    rewrites: dict[Revision, str],
) -> MarkdownSection | None:
    """Consume one retained section, returning only revisions needing a transfer."""
    updated = next(retained, None)
    if updated is None:
        raise ValueError("Filing would remove an unrelated lesson.")
    if revision_digest(original) == revision_digest(updated):
        return None
    # Repairing a link in surrounding prose can change only the context digest.
    if original.content != updated.content:
        key = (path, digest_payload(original.content))
        if rewrites.get(key) != digest_payload(updated.content):
            raise ValueError("Filing would change unrelated guidance.")
    return updated


def permission_transfers(
    snapshot: SourceSnapshot,
    prepared: PreparedMove,
    permissions: dict[str, Permission],
    attempt: str,
) -> dict[Permission, Permission]:
    """Verify all retained revisions in source order, even those without grants."""
    final = snapshot.matcher_for(tuple(chain.from_iterable(prepared.sections.values())))
    moved = {original.identity: updated for original, updated in prepared.pairs}
    transfers = {}
    for path, previous in snapshot.sections_by_path.items():
        retained = iter(prepared.sections[path])
        for original in previous:
            updated = moved.get(original.identity)
            if updated is None:
                updated = _retained_revision(
                    path, original, retained, prepared.rewrites
                )
            if updated is None:
                continue
            entry = permissions.get(original.identity)
            if entry is None:
                continue
            if (
                len(snapshot.lesson_matcher.find_equivalent_copies(original)) != 1
                or len(final.find_equivalent_copies(updated)) != 1
            ):
                raise ValueError("Filing would create an ambiguous permission.")
            transfers[entry] = Permission.issue(
                updated, attempt, entry.issuance_id, entry.topic, entry.replaced
            )
    return transfers

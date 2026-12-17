"""Recover lesson locations from journaled publications and captured Markdown."""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from crewplane.core.memory.learning import LearningOutcome, Proposal
from crewplane.core.memory.models import digest_payload
from crewplane.core.memory.project import MEMORY_FILE, MEMORY_ROOT, canonical_markdown
from crewplane.core.memory.sections import MarkdownSection

from .publication_append_evidence import same_lesson_evidence
from .publication_append_evidence import (
    verified_append_lessons as _verified_append_lessons,
)
from .publication_journal import Operation, WriteJournal
from .publication_locations import (
    PublicationLocations,
    PublicationSources,
    PublicationView,
    publication_sources,
    report_paths,
)
from .snapshot import SourceFile


def finish_pending(
    outcome: LearningOutcome,
    state: Literal["saved", "unsaved", "save_unconfirmed"],
    reason: str,
    proposal_ids: set[str] | None = None,
) -> LearningOutcome:
    """Finalize selected pending proposals and refresh inherited duplicate paths.

    None selects all pending proposals; an empty set selects none. Saved
    proposals receive their intended path, and other finalized proposals have
    no locations. Duplicates inherit paths even when no proposal was selected.
    """
    proposals = []
    for proposal in outcome.proposals:
        if proposal.disposition == "pending" and (
            proposal_ids is None or proposal.proposal_id in proposal_ids
        ):
            actual_paths = (proposal.intended_path,) if state == "saved" else ()
            proposal = proposal.model_copy(
                update={
                    "disposition": state,
                    "reason": reason,
                    "actual_paths": actual_paths,
                    "last_confirmed_paths": actual_paths
                    if state == "saved"
                    else proposal.last_confirmed_paths,
                }
            )
        proposals.append(proposal)
    return outcome.model_copy(
        update={"proposals": tuple(proposals)}
    ).with_duplicate_locations()


def record_save_observation(
    proposal: Proposal, locations: tuple[str, ...], append_observed: bool
) -> Proposal:
    """Record verified current paths without discarding a confirmed past save.

    With no verified paths, an observed append or previously saved proposal
    remains saved but has no confirmed current location. Otherwise the save
    itself is unconfirmed.
    """
    if locations:
        disposition, reason = "saved", "observed_locations"
    elif append_observed or proposal.disposition == "saved":
        disposition, reason = "saved", "current_location_unconfirmed"
    else:
        disposition, reason = "save_unconfirmed", "inspect_before_copying"
    return proposal.model_copy(
        update={
            "disposition": disposition,
            "reason": reason,
            "actual_paths": locations,
            "last_confirmed_paths": locations
            or proposal.last_confirmed_paths
            or proposal.actual_paths
            or ((proposal.intended_path,) if append_observed else ()),
        }
    )


def verify_append_locations(
    outcome: LearningOutcome,
    root_sections: tuple[MarkdownSection, ...],
    file: SourceFile | None = None,
) -> LearningOutcome:
    """Recheck saved lessons against the source file and its standalone sections.

    Without a source file, no location is verified. Losing location evidence
    clears the reported paths, including inherited duplicate paths, without
    undoing the historical save.
    """
    verified = (
        _verified_append_lessons(outcome, file.path, root_sections, file)
        if file is not None
        else set()
    )
    return outcome.model_copy(
        update={
            "proposals": tuple(
                record_save_observation(p, (), True)
                if p.disposition == "saved" and p.proposal_id not in verified
                else p
                for p in outcome.proposals
            )
        }
    ).with_duplicate_locations()


def _reconcile_renamed_append(
    outcome: LearningOutcome, sources: PublicationSources, append: Operation, path: str
) -> LearningOutcome:
    memory_root = sources.memory_root
    renamed = memory_root / path
    paths = report_paths(outcome, memory_root) | {append.path, path}
    sections = sources.sections_at(paths)
    verified = _verified_append_lessons(
        outcome,
        sources.current_path(append.path),
        sections[path],
        sources.files[path],
    )
    updated = _record_append_locations(outcome, append, renamed, verified)
    return PublicationLocations(
        memory_root,
        sections,
        {append.path: path},
        aliases=sources.aliases,
        resolve_alias=sources.resolve_alias,
    ).verify_outcome(updated)


def _record_append_locations(
    outcome: LearningOutcome,
    append: Operation,
    source: Path,
    verified: set[str],
) -> LearningOutcome:
    return outcome.model_copy(
        update={
            "proposals": tuple(
                record_save_observation(
                    p,
                    (str(source),) if p.proposal_id in verified else (),
                    append.observed,
                )
                if p.proposal_id in append.proposals
                else p
                for p in outcome.proposals
            )
        }
    )


def _reconcile_single_append(
    outcome: LearningOutcome, sources: PublicationSources, append: Operation
) -> LearningOutcome:
    path = sources.confirmed_append(append)
    if path is not None and path != append.path:
        return _reconcile_renamed_append(outcome, sources, append, path)
    return _reconcile_current_append(outcome, sources, append, path)


def _reconcile_current_append(
    outcome: LearningOutcome,
    sources: PublicationSources,
    append: Operation,
    confirmed_path: str | None,
) -> LearningOutcome:
    memory_root = sources.memory_root
    paths = report_paths(outcome, memory_root)
    current_path = sources.current_path(append.path)
    observed = append.observed or any(
        proposal.disposition == "saved" for proposal in outcome.proposals
    )
    if observed and confirmed_path is None:
        paths.add(current_path)
    sections = sources.sections_at(paths)
    if confirmed_path == append.path:
        outcome = finish_pending(outcome, "saved", "published_fingerprint_confirmed")
    elif not observed and sources.matches_original(append):
        outcome = finish_pending(outcome, "unsaved", "original_fingerprint_confirmed")
    else:
        verified: set[str] = set()
        if observed:
            verified = _verified_append_lessons(
                outcome,
                current_path,
                sections.get(current_path, ()),
                sources.files.get(current_path),
            )
        outcome = _record_append_locations(
            outcome, append, memory_root / current_path, verified
        )
    return PublicationLocations(
        memory_root,
        sections,
        aliases=sources.aliases,
        resolve_alias=sources.resolve_alias,
    ).verify_outcome(outcome)


def reconcile_append(
    outcome: LearningOutcome,
    project: Path,
    journal: WriteJournal,
    current: PublicationView | None = None,
) -> LearningOutcome:
    """Validate the learning attempt before reconciling its publication evidence.

    Use the supplied snapshot or acquire current sources for the journaled
    checkout and memory directory. Raise ValueError for a mismatched journal.
    """
    if (
        any(
            p.operation == "update" and p.disposition == "pending"
            for p in outcome.proposals
        )
        or any(op.stage == "update" for op in journal.operations)
        or sum(op.stage == "append" for op in journal.operations) > 1
    ):
        from .lesson_publication import reconcile_publications

        return reconcile_publications(outcome, project, journal, current)
    outcome, append = _prepare_append_recovery(outcome, journal)
    memory_root = project / MEMORY_ROOT
    paths = tuple(dict.fromkeys(op.path for op in journal.operations))
    paths += tuple(sorted(report_paths(outcome, memory_root).difference(paths)))
    sources = publication_sources(
        project, journal.checkout, journal.directory, paths, current
    )
    recovered = (
        _reconcile_organization(outcome, sources, journal)
        if len(journal.operations) > 1
        else _reconcile_single_append(outcome, sources, append)
    )
    return recovered


def _prepare_append_recovery(
    outcome: LearningOutcome, journal: WriteJournal
) -> tuple[LearningOutcome, Operation]:
    if (
        journal.identity != outcome.identity
        or journal.baseline_id != outcome.baseline_id
    ):
        raise ValueError(
            "Write journal identity does not match the original learning attempt."
        )
    append = journal.operations[0]
    for ids, reason in (
        (journal.incomplete_proposals, "unsafe_markdown_append"),
        (journal.capacity_proposals, "capacity_limit"),
    ):
        if not ids:
            continue
        rejected = set(ids)
        eligible = {
            p.proposal_id
            for p in outcome.proposals
            if p.disposition == "pending"
            or (p.disposition == "unsaved" and p.reason == reason)
        }
        if not rejected <= eligible or rejected.intersection(append.proposals):
            raise ValueError("Write journal does not match the rejected proposals.")
        outcome = finish_pending(outcome, "unsaved", reason, rejected)
    pending = tuple(
        p.proposal_id
        for p in outcome.proposals
        if p.disposition in {"pending", "saved"}
    )
    if (
        append.stage != "append"
        or append.path.casefold() != MEMORY_FILE.casefold()
        or append.proposals != pending
    ):
        raise ValueError("Write journal does not match the original proposals.")
    return outcome, append


@dataclass(frozen=True)
class _JournaledMove:
    append: Operation
    copy: Operation
    removal: Operation
    post_append_operations: tuple[Operation, ...]


def _move_operations(journal: WriteJournal) -> _JournaledMove:
    append, *moves = journal.operations
    if any(
        not canonical_markdown(op.path)
        or not set(op.proposals) <= set(append.proposals)
        for op in moves
    ):
        raise ValueError("Organizer journal does not identify the original lessons.")
    copies = [op for op in moves if op.stage == "copy"]
    removals = [op for op in moves if op.stage == "remove"]
    if (
        len(copies) != 1
        or len(removals) != 1
        or copies[0].proposals != removals[0].proposals
    ):
        raise ValueError("Organizer journal does not describe one complete move.")
    return _JournaledMove(append, copies[0], removals[0], tuple(moves))


@dataclass(frozen=True)
class _OrganizationEvidence:
    finished: bool
    root_path: str
    copy_path: str
    confirmed_append_path: str | None
    final_root_operation: Operation | None
    root_fingerprint_confirmed: bool
    copy_fingerprint_confirmed: bool
    root_lesson_ids: set[str]
    renamed_lesson_ids: set[str]
    root_content_digests: set[str]
    copy_content_digests: set[str]
    sections: dict[str, tuple[MarkdownSection, ...]]


def _collect_organization_evidence(
    outcome: LearningOutcome, sources: PublicationSources, move: _JournaledMove
) -> _OrganizationEvidence:
    append, copied = move.append, move.copy
    manifest = sources.manifest
    # The append fingerprint can be superseded by the final root operation.
    finished = all(
        manifest.get(sources.current_path(op.path)) == op.after
        for op in move.post_append_operations
    )
    append_path = sources.confirmed_append(append)
    current_root = sources.current_path(append.path)
    final_root = next(
        (op for op in reversed(move.post_append_operations) if op.path == append.path),
        None,
    )
    root_confirmed = (
        final_root is not None and manifest.get(current_root) == final_root.after
    )
    original_copy = sources.current_path(copied.path)
    current_copy = sources.operation_path(copied)
    copy_confirmed = (
        current_copy == original_copy and manifest.get(current_copy) == copied.after
    )
    paths = report_paths(outcome, sources.memory_root) | {
        append.path,
        move.removal.path,
    }
    paths.add(current_copy)
    if append_path is not None:
        paths.add(append_path)
    sections = sources.sections_at(paths)
    renamed_lesson_ids = (
        _verified_append_lessons(
            outcome,
            current_root,
            sections[append_path],
            sources.files[append_path],
        )
        if append_path is not None and append_path != current_root
        else set()
    )
    copy_content_digests = (
        {
            digest_payload(section.content)
            for section in sections[current_copy]
            if current_copy == original_copy
            or same_lesson_evidence(original_copy, current_copy, section.content)
        }
        if not copy_confirmed and copied.copied_lessons
        else set()
    )
    root_lesson_ids = _verified_append_lessons(
        outcome, current_root, sections[current_root], sources.files.get(current_root)
    )
    root_content_digests = (
        {digest_payload(section.content) for section in sections[current_root]}
        if final_root is not None and final_root.repaired_lessons and not root_confirmed
        else set()
    )
    return _OrganizationEvidence(
        finished=finished,
        root_path=current_root,
        copy_path=current_copy,
        confirmed_append_path=append_path,
        final_root_operation=final_root,
        root_fingerprint_confirmed=root_confirmed,
        copy_fingerprint_confirmed=copy_confirmed,
        root_lesson_ids=root_lesson_ids,
        renamed_lesson_ids=renamed_lesson_ids,
        root_content_digests=root_content_digests,
        copy_content_digests=copy_content_digests,
        sections=sections,
    )


def _organization_locations(
    proposal_id: str,
    move: _JournaledMove,
    evidence: _OrganizationEvidence,
    memory_root: Path,
) -> tuple[str, ...]:
    moved = proposal_id in move.copy.proposals
    final_root = evidence.final_root_operation
    append_path = evidence.confirmed_append_path
    locations = []
    if proposal_id in evidence.root_lesson_ids or (
        not moved
        and final_root is not None
        and (
            evidence.root_fingerprint_confirmed
            or final_root.repaired_lessons.get(proposal_id)
            in evidence.root_content_digests
        )
    ):
        locations.append(str(memory_root / evidence.root_path))
    elif append_path is not None and (
        append_path == evidence.root_path or proposal_id in evidence.renamed_lesson_ids
    ):
        locations.append(str(memory_root / append_path))
    if moved and (
        evidence.copy_fingerprint_confirmed
        or move.copy.copied_lessons.get(proposal_id) in evidence.copy_content_digests
    ):
        locations.append(str(memory_root / evidence.copy_path))
    return tuple(dict.fromkeys(locations))


def interrupted_move_reason(sources: PublicationSources, journal: WriteJournal) -> str:
    """Identify both files even when the move only affects earlier lessons."""
    paths = (
        f"{MEMORY_ROOT}/{sources.operation_path(op)}"
        for stage in ("remove", "copy")
        for op in journal.operations
        if op.stage == stage
    )
    files = " and ".join(paths) or "the original and destination files"
    return f"Interrupted move. From the checkout root, inspect {files}."


def _reconcile_organization(
    outcome: LearningOutcome, sources: PublicationSources, journal: WriteJournal
) -> LearningOutcome:
    move = _move_operations(journal)
    evidence = _collect_organization_evidence(outcome, sources, move)
    memory_root = sources.memory_root
    duplicates = PublicationLocations(
        memory_root,
        evidence.sections,
        {move.removal.path: move.copy.path},
        move.post_append_operations,
        sources.aliases,
        resolve_alias=sources.resolve_alias,
    )
    proposals = tuple(
        record_save_observation(
            proposal,
            _organization_locations(proposal.proposal_id, move, evidence, memory_root),
            move.append.observed,
        )
        if proposal.proposal_id in move.append.proposals
        else proposal
        for proposal in outcome.proposals
    )
    updated = outcome.model_copy(
        update={
            "proposals": proposals,
            "organization_status": "succeeded" if evidence.finished else "unconfirmed",
            "organization_reason": ""
            if evidence.finished
            else interrupted_move_reason(sources, journal),
        }
    )
    return duplicates.verify_outcome(updated)

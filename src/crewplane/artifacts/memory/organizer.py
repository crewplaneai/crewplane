"""Move complete, verified Markdown sections with copy-before-removal publication."""

import hashlib
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Literal

from crewplane.core.memory.learning import LearningOutcome, find_duplicate_section
from crewplane.core.memory.models import digest_payload
from crewplane.core.memory.project import MEMORY_ROOT
from crewplane.core.memory.sections import (
    MarkdownSection,
    SectionBudget,
    section_markdown,
)

from .io import complete_memory_io
from .organizer_links import FindMovedTarget, rewrite_links
from .organizer_plan import Move, choose_move, plan_move
from .publication_journal import Operation, WriteJournal, read_journal, write_journal
from .publication_locations import (
    DuplicateLocations,
    confirmed_append_path,
    duplicate_assertion,
    duplicate_path,
)
from .publication_recovery import (
    reconcile_append,
    verify_append_locations,
)
from .snapshot import SourceFile, SourceSnapshot, capture_snapshot
from .writer import (
    LearningDisabled,
    expect_snapshot,
    publish_operation,
    validate_corpus,
    writer_lock,
)

type _SectionInventory = dict[str, tuple[MarkdownSection, ...]]


@dataclass(frozen=True)
class _PreparedMove:
    replacements: dict[str, bytes]
    operations: tuple[Operation, ...]
    sections: _SectionInventory
    moved_proposal_ids: tuple[str, ...]


@dataclass(frozen=True)
class _ReadyToOrganize:
    snapshot: SourceSnapshot
    append_path: str
    locations: DuplicateLocations


def _repaired_lesson_digests(
    outcome: LearningOutcome,
    memory_root: Path,
    before: _SectionInventory,
    after: _SectionInventory,
    find_moved: FindMovedTarget,
    root_path: str,
    root_aliases: dict[str, str],
) -> dict[str, dict[str, str]]:
    repairs: dict[str, dict[str, str]] = defaultdict(dict)
    for proposal in outcome.proposals:
        saved = proposal.disposition == "saved"
        path = root_path if saved else duplicate_path(proposal, memory_root)
        if path is None or before.get(path) == after.get(path):
            continue
        heading, meaning = duplicate_assertion(proposal, root_aliases)
        original = find_duplicate_section(
            before.get(path, ()), heading, meaning, proposal.topic, root_aliases
        )
        if original is None or (saved and original.markdown != proposal.markdown):
            continue
        try:
            rewritten = rewrite_links(original.markdown, path, path, find_moved)
        except ValueError:
            continue
        if rewritten == original.markdown:
            continue
        retained = next(
            (
                section
                for section in after.get(path, ())
                if section.markdown == rewritten and section.scope == original.scope
            ),
            None,
        )
        if retained is not None:
            repairs[path][proposal.proposal_id] = digest_payload(retained.content)
    return repairs


def _copied_lesson_digests(
    proposals: dict[str, str],
    source: tuple[MarkdownSection, ...],
    destination: tuple[MarkdownSection, ...],
) -> dict[str, str]:
    if not proposals:
        return {}
    meanings = {section.markdown: section.meaning for section in source}
    contents: dict[str, set[str]] = defaultdict(set)
    for section in destination:
        contents[section.meaning].add(digest_payload(section.content))
    digests = {}
    for proposal_id, markdown in proposals.items():
        if len(matches := contents[meanings[markdown]]) == 1:
            digests[proposal_id] = next(iter(matches))
    return digests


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


def _partially_overlaps_saved_proposal(
    sections: tuple[MarkdownSection, ...], outcome: LearningOutcome
) -> bool:
    saved_markdown = tuple(
        proposal.markdown
        for proposal in outcome.proposals
        if proposal.disposition == "saved"
    )
    return any(
        section.markdown != markdown
        and (section.markdown in markdown or markdown in section.markdown)
        for section in sections
        for markdown in saved_markdown
    )


def _prepare_move(
    snapshot: SourceSnapshot,
    outcome: LearningOutcome,
    move: Move,
    original_sections: _SectionInventory,
    append: Operation,
) -> _PreparedMove:
    if move.source == append.path and _partially_overlaps_saved_proposal(
        move.sections, outcome
    ):
        raise ValueError("The move would split a confirmed proposal.")
    proposed_sections: _SectionInventory = {}
    replacements, find_moved = plan_move(
        snapshot, move, original_sections, proposed_sections, append.path
    )
    manifest = dict(snapshot.manifest)
    appended_ids = set(append.proposals)
    moved_markdown = {s.markdown for s in move.sections}
    moved_proposals = {
        p.proposal_id: p.markdown
        for p in outcome.proposals
        if p.proposal_id in appended_ids and p.markdown in moved_markdown
    }
    moved_proposal_ids = tuple(moved_proposals)
    operations = _move_operations(move, replacements, manifest, moved_proposal_ids)
    parsed = _validate_intermediate_corpora(
        snapshot, original_sections, proposed_sections, replacements, operations
    )
    memory_root = snapshot.project_root / MEMORY_ROOT
    root_aliases = snapshot.root_aliases
    repairs = _repaired_lesson_digests(
        outcome,
        memory_root,
        original_sections,
        parsed,
        find_moved,
        append.path,
        root_aliases,
    )
    copied_digests = _copied_lesson_digests(
        moved_proposals, move.sections, parsed[move.destination]
    )
    evidenced_operations = tuple(
        op.model_copy(
            update={
                "repaired_lessons": repairs.get(op.path, {}),
                "copied_lessons": copied_digests if op.stage == "copy" else {},
            }
        )
        for op in operations
    )
    return _PreparedMove(replacements, evidenced_operations, parsed, moved_proposal_ids)


def _publish_move(
    fd: int,
    snapshot: SourceSnapshot,
    result_dir: Path,
    journal: WriteJournal,
    prepared: _PreparedMove,
    learning_enabled: Callable[[], bool] | None,
) -> SourceSnapshot:
    operations = prepared.operations
    completed = list(journal.operations)
    write_journal(
        result_dir, journal.model_copy(update={"operations": (*completed, *operations)})
    )
    expected = snapshot
    for index, operation in enumerate(operations):
        payload = prepared.replacements[operation.path]
        publish_operation(fd, expected, operation, payload, learning_enabled)
        completed.append(operation.model_copy(update={"observed": True}))
        write_journal(
            result_dir,
            journal.model_copy(
                update={"operations": (*completed, *operations[index + 1 :])}
            ),
        )
        confirmed_files = {f.path: f for f in expected.files}
        confirmed_files[operation.path] = SourceFile(
            operation.path, payload, operation.after
        )
        expected = replace(
            expected, files=tuple(confirmed_files[p] for p in sorted(confirmed_files))
        )
    return expected


def _confirmed_move_outcome(
    snapshot: SourceSnapshot,
    outcome: LearningOutcome,
    move: Move,
    prepared: _PreparedMove,
) -> LearningOutcome:
    memory_root = snapshot.project_root / MEMORY_ROOT
    destination = memory_root / move.destination
    duplicates = DuplicateLocations(
        memory_root,
        prepared.sections,
        (move.source, move.destination),
        prepared.operations,
        snapshot.root_aliases,
    )
    updated = outcome.model_copy(
        update={
            "organization_status": "succeeded",
            "proposals": tuple(
                p.model_copy(update={"actual_paths": (str(destination),)})
                if p.proposal_id in prepared.moved_proposal_ids
                else p
                for p in outcome.proposals
            ),
        }
    )
    return duplicates.verify_outcome(updated)


def _execute(
    fd: int,
    snapshot: SourceSnapshot,
    result_dir: Path,
    outcome: LearningOutcome,
    move: Move,
    original_sections: _SectionInventory,
    learning_enabled: Callable[[], bool] | None,
) -> LearningOutcome:
    journal = read_journal(result_dir)
    if journal.identity != outcome.identity:
        raise ValueError("Original learning attempt changed.")
    prepared = _prepare_move(
        snapshot, outcome, move, original_sections, journal.operations[0]
    )
    expected = _publish_move(
        fd, snapshot, result_dir, journal, prepared, learning_enabled
    )
    expect_snapshot(expected)
    return _confirmed_move_outcome(snapshot, outcome, move, prepared)


def _defer_organization(
    outcome: LearningOutcome, renamed: bool = False
) -> LearningOutcome:
    append_located = any(
        p.disposition == "saved" and p.actual_paths for p in outcome.proposals
    )
    if not append_located:
        reason = "The confirmed append or its checkout changed before organization. Inspect the original append location."
    elif renamed:
        reason = "The confirmed append file was renamed before organization."
    else:
        reason = "A memory topic could not be prepared for organization."
    return outcome.model_copy(
        update={"organization_status": "deferred", "organization_reason": reason}
    )


def _clear_unverified_locations(
    outcome: LearningOutcome, memory_root: Path
) -> LearningOutcome:
    verified = DuplicateLocations(memory_root, {}).verify_outcome(outcome)
    return verify_append_locations(verified, ())


async def _recover_preflight(
    outcome: LearningOutcome,
    project: Path,
    memory_root: Path,
    journal: WriteJournal | None,
    snapshot: SourceSnapshot | None,
) -> LearningOutcome:
    if journal is not None:
        try:
            verified = await complete_memory_io(
                partial(reconcile_append, outcome, project, journal, snapshot)
            )
            return _defer_organization(verified)
        except (OSError, ValueError):
            pass
    return _defer_organization(_clear_unverified_locations(outcome, memory_root))


async def _preflight_organization(
    project: Path,
    results: Path,
    outcome: LearningOutcome,
) -> _ReadyToOrganize | LearningOutcome:
    memory_root = project / MEMORY_ROOT
    journal = None
    snapshot = None
    try:
        journal = await complete_memory_io(partial(read_journal, results))
        snapshot = await complete_memory_io(partial(capture_snapshot, project))
        memory_root = snapshot.project_root / MEMORY_ROOT
        if (
            journal.identity != outcome.identity
            or journal.baseline_id != outcome.baseline_id
            or (snapshot.checkout, snapshot.directory)
            != (journal.checkout, journal.directory)
        ):
            raise ValueError("The original append could not be verified.")
        append = journal.operations[0]
        manifest = dict(snapshot.manifest)
        append_path = confirmed_append_path(manifest, append, True)
        if append_path not in (None, append.path) or append.path not in manifest:
            verified = await complete_memory_io(
                partial(reconcile_append, outcome, project, journal, snapshot)
            )
            return _defer_organization(verified, renamed=True)
        root_aliases = snapshot.root_aliases
        budget = SectionBudget()
        parsed = {
            f.path: section_markdown(f.path, f.data, budget) for f in snapshot.files
        }
    except (OSError, ValueError):
        return await _recover_preflight(
            outcome, project, memory_root, journal, snapshot
        )
    verified = (
        outcome
        if manifest[append.path] == append.after
        else verify_append_locations(outcome, parsed[append.path], snapshot.root_file)
    )
    current = DuplicateLocations(memory_root, parsed, aliases=root_aliases)
    if verified != outcome:
        return _defer_organization(current.verify_outcome(verified))
    return _ReadyToOrganize(snapshot, append.path, current)


async def _recover_move(
    outcome: LearningOutcome,
    project: Path,
    results: Path,
    memory_root: Path,
    error: OSError | ValueError,
) -> LearningOutcome:
    try:
        journal = read_journal(results)
        verified = await complete_memory_io(
            partial(reconcile_append, outcome, project, journal)
        )
        if isinstance(error, LearningDisabled):
            return verified.model_copy(
                update={
                    "organization_status": "unconfirmed"
                    if any(op.observed for op in journal.operations[1:])
                    else "deferred",
                    "organization_reason": str(error),
                }
            )
        if len(journal.operations) > 1:
            return verified
    except (OSError, ValueError):
        verified = _clear_unverified_locations(outcome, memory_root)
    return verified.model_copy(
        update={
            "organization_status": "failed",
            "organization_reason": "Organization stopped before all moves could be confirmed. Inspect the original and destination files.",
        }
    )


async def organize_lessons(
    project: Path,
    results: Path,
    outcome: LearningOutcome,
    learning_enabled: Callable[[], bool] | None = None,
) -> LearningOutcome:
    """Organize saved lessons without changing the recorded append outcome.

    If no move qualifies, return the outcome with duplicate locations verified
    against the current corpus. On recoverable failure, report organization
    status separately and retain only verifiable current locations.

    Raises:
        asyncio.CancelledError: If cancelled. Any in-flight publication
            finishes before its writer lock is released.
    """
    ready = await _preflight_organization(project, results, outcome)
    if isinstance(ready, LearningOutcome):
        return ready
    snapshot = ready.snapshot
    current = ready.locations
    try:
        move = choose_move(snapshot, outcome, current.sections, ready.append_path)
        if move is None:
            return current.verify_outcome(outcome)
        async with writer_lock(snapshot) as fd:
            return await complete_memory_io(
                partial(
                    _execute,
                    fd,
                    snapshot,
                    results,
                    outcome,
                    move,
                    current.sections,
                    learning_enabled,
                )
            )
    except (OSError, ValueError) as error:
        return await _recover_move(
            outcome, project, results, current.memory_root, error
        )

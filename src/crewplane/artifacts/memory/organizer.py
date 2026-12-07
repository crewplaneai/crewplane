"""Move complete, verified Markdown sections with copy-before-removal publication."""

import hashlib
from collections import defaultdict
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from pathlib import Path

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
from .publication_journal import Operation, read_journal, write_journal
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


def _repaired_lesson_digests(
    outcome: LearningOutcome,
    memory_root: Path,
    before: dict[str, tuple[MarkdownSection, ...]],
    after: dict[str, tuple[MarkdownSection, ...]],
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
        if rewritten != original.markdown:
            for retained in after.get(path, ()):
                if retained.markdown == rewritten and retained.scope == original.scope:
                    repairs[path][proposal.proposal_id] = digest_payload(
                        retained.content
                    )
                    break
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


def _execute(
    fd: int,
    snapshot: SourceSnapshot,
    result_dir: Path,
    outcome: LearningOutcome,
    move: Move,
    original_sections: dict[str, tuple[MarkdownSection, ...]],
    learning_enabled: Callable[[], bool] | None,
) -> LearningOutcome:
    journal = read_journal(result_dir)
    if journal.identity != outcome.identity:
        raise ValueError("Original learning attempt changed.")
    append = journal.operations[0]
    if move.source == append.path and any(
        section.markdown != proposal.markdown
        and (
            section.markdown in proposal.markdown
            or proposal.markdown in section.markdown
        )
        for section in move.sections
        for proposal in outcome.proposals
        if proposal.disposition == "saved"
    ):
        raise ValueError("The move would split a confirmed proposal.")
    proposed_sections: dict[str, tuple[MarkdownSection, ...]] = {}
    replacements, find_moved = plan_move(
        snapshot, move, original_sections, proposed_sections, append.path
    )
    parsed = original_sections.copy()
    manifest = dict(snapshot.manifest)
    appended_ids = set(append.proposals)
    moved_markdown = {s.markdown for s in move.sections}
    moved_proposals = {
        p.proposal_id: p.markdown
        for p in outcome.proposals
        if p.proposal_id in appended_ids and p.markdown in moved_markdown
    }
    ids = tuple(moved_proposals)
    order = (
        move.destination,
        *(p for p in replacements if p not in {move.destination, move.source}),
        move.source,
    )
    operations = tuple(
        Operation(
            path=p,
            before=manifest.get(p),
            after=digest,
            proposals=ids,
            stage="copy"
            if p == move.destination
            else "remove"
            if p == move.source
            else "links",
        )
        for p in order
        if (digest := hashlib.sha256(replacements[p]).hexdigest()) != manifest.get(p)
    )
    files = {f.path: f.data for f in snapshot.files}
    for operation in operations:
        files[operation.path] = replacements[operation.path]
        parsed.pop(operation.path, None)
        if operation.path in proposed_sections:
            parsed[operation.path] = proposed_sections[operation.path]
        validate_corpus(files, parsed)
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
    operations = tuple(
        op.model_copy(
            update={
                "repaired_lessons": repairs.get(op.path, {}),
                "copied_lessons": copied_digests if op.stage == "copy" else {},
            }
        )
        for op in operations
    )
    completed = list(journal.operations)
    write_journal(
        result_dir, journal.model_copy(update={"operations": (*completed, *operations)})
    )
    expected = snapshot
    for index, operation in enumerate(operations):
        payload = replacements[operation.path]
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
    expect_snapshot(expected)
    destination = memory_root / move.destination
    duplicates = DuplicateLocations(
        memory_root, parsed, (move.source, move.destination), operations, root_aliases
    )
    updated = outcome.model_copy(
        update={
            "organization_status": "succeeded",
            "proposals": tuple(
                p.model_copy(update={"actual_paths": (str(destination),)})
                if p.proposal_id in ids
                else p
                for p in outcome.proposals
            ),
        }
    )
    return duplicates.verify_outcome(updated)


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


async def organize_lessons(
    project: Path,
    results: Path,
    outcome: LearningOutcome,
    learning_enabled: Callable[[], bool] | None = None,
) -> LearningOutcome:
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
        if journal is not None:
            try:
                verified = await complete_memory_io(
                    partial(reconcile_append, outcome, project, journal, snapshot)
                )
                return _defer_organization(verified)
            except (OSError, ValueError):
                pass
        verified = DuplicateLocations(memory_root, {}).verify_outcome(outcome)
        return _defer_organization(verify_append_locations(verified, ()))
    verified = (
        outcome
        if manifest[append.path] == append.after
        else verify_append_locations(outcome, parsed[append.path], snapshot.root_file)
    )
    current = DuplicateLocations(memory_root, parsed, aliases=root_aliases)
    if verified != outcome:
        return _defer_organization(current.verify_outcome(verified))
    try:
        move = choose_move(snapshot, outcome, parsed, append.path)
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
                    parsed,
                    learning_enabled,
                )
            )
    except (OSError, ValueError) as error:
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
            verified = DuplicateLocations(memory_root, {}).verify_outcome(outcome)
            verified = verify_append_locations(verified, ())
        return verified.model_copy(
            update={
                "organization_status": "failed",
                "organization_reason": "Organization stopped before all moves could be confirmed. Inspect the original and destination files.",
            }
        )

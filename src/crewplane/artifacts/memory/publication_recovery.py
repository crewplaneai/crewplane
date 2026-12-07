"""Recover lesson locations from journaled publications and captured Markdown."""

from pathlib import Path, PurePosixPath
from typing import Literal

from crewplane.core.memory.learning import (
    LearningOutcome,
    Proposal,
    has_standalone_scope,
)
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
from crewplane.core.memory.models import digest_payload
from crewplane.core.memory.project import MEMORY_FILE, MEMORY_ROOT, canonical_markdown
from crewplane.core.memory.sections import MarkdownSection

from .publication_journal import Operation, WriteJournal
from .publication_locations import (
    DuplicateLocations,
    PublicationSources,
    duplicate_paths,
    publication_sources,
)
from .snapshot import SourceFile, SourceSnapshot


def finish_pending(
    outcome: LearningOutcome,
    state: Literal["saved", "unsaved", "save_unconfirmed"],
    reason: str,
    proposal_ids: set[str] | None = None,
) -> LearningOutcome:
    return outcome.model_copy(
        update={
            "proposals": tuple(
                p.model_copy(
                    update={
                        "disposition": state,
                        "reason": reason,
                        "actual_paths": (p.intended_path,) if state == "saved" else (),
                    }
                )
                if p.disposition == "pending"
                and (proposal_ids is None or p.proposal_id in proposal_ids)
                else p
                for p in outcome.proposals
            )
        }
    ).with_duplicate_locations()


def record_save_observation(
    proposal: Proposal, locations: tuple[str, ...], append_observed: bool
) -> Proposal:
    if locations:
        disposition, reason = "saved", "observed_locations"
    elif append_observed or proposal.disposition == "saved":
        disposition, reason = "saved", "current_location_unconfirmed"
    else:
        disposition, reason = "save_unconfirmed", "inspect_before_copying"
    return proposal.model_copy(
        update={"disposition": disposition, "reason": reason, "actual_paths": locations}
    )


def verify_append_locations(
    outcome: LearningOutcome,
    root_sections: tuple[MarkdownSection, ...],
    file: SourceFile | None = None,
) -> LearningOutcome:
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


def _verified_append_lessons(
    outcome: LearningOutcome,
    original_path: str,
    current_sections: tuple[MarkdownSection, ...],
    file: SourceFile | None,
) -> set[str]:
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


def _reconcile_renamed_append(
    outcome: LearningOutcome, sources: PublicationSources, append: Operation, path: str
) -> LearningOutcome:
    memory_root = sources.memory_root
    renamed = memory_root / path
    paths = duplicate_paths(outcome, memory_root) | {append.path, path}
    sections = sources.sections_at(paths)
    verified = _verified_append_lessons(
        outcome,
        sources.current_path(append.path),
        sections[path],
        sources.files[path],
    )
    updated = _record_append_locations(outcome, append, renamed, verified)
    return DuplicateLocations(
        memory_root, sections, (append.path, path), aliases=sources.aliases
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
    memory_root = sources.memory_root
    paths = duplicate_paths(outcome, memory_root)
    current_path = sources.current_path(append.path)
    observed = append.observed or any(
        proposal.disposition == "saved" for proposal in outcome.proposals
    )
    if observed and path is None:
        paths.add(current_path)
    sections = sources.sections_at(paths)
    if path == append.path:
        outcome = finish_pending(outcome, "saved", "published_fingerprint_confirmed")
    elif not observed and sources.matches_original(append):
        outcome = finish_pending(outcome, "unsaved", "original_fingerprint_confirmed")
    else:
        verified = (
            _verified_append_lessons(
                outcome,
                current_path,
                sections.get(current_path, ()),
                sources.files.get(current_path),
            )
            if observed
            else set()
        )
        outcome = _record_append_locations(
            outcome, append, memory_root / current_path, verified
        )
    return DuplicateLocations(
        memory_root, sections, aliases=sources.aliases
    ).verify_outcome(outcome)


def reconcile_append(
    outcome: LearningOutcome,
    project: Path,
    journal: WriteJournal,
    current: SourceSnapshot | None = None,
) -> LearningOutcome:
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
    memory_root = project / MEMORY_ROOT
    paths = tuple(dict.fromkeys(op.path for op in journal.operations))
    paths += tuple(sorted(duplicate_paths(outcome, memory_root).difference(paths)))
    sources = publication_sources(
        project, journal.checkout, journal.directory, paths, current
    )
    if len(journal.operations) > 1:
        return _reconcile_organization(outcome, sources, journal)
    return _reconcile_single_append(outcome, sources, append)


def _move_operations(
    moves: list[Operation], append: Operation
) -> tuple[Operation, Operation]:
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
    return copies[0], removals[0]


def _reconcile_organization(
    outcome: LearningOutcome, sources: PublicationSources, journal: WriteJournal
) -> LearningOutcome:
    append, *moves = journal.operations
    copied, removed = _move_operations(moves, append)
    manifest = sources.manifest
    finished = all(
        manifest.get(sources.current_path(op.path)) == op.after for op in moves
    )
    append_path = sources.confirmed_append(append)
    current_root = sources.current_path(append.path)
    final_root = next((op for op in reversed(moves) if op.path == append.path), None)
    root_confirmed = (
        final_root is not None and manifest.get(current_root) == final_root.after
    )
    current_copy = sources.current_path(copied.path)
    copy_confirmed = manifest.get(current_copy) == copied.after
    memory_root = sources.memory_root
    paths = duplicate_paths(outcome, memory_root) | {append.path, removed.path}
    paths.add(current_copy)
    if append_path is not None:
        paths.add(append_path)
    sections = sources.sections_at(paths)
    renamed_lessons = (
        _verified_append_lessons(
            outcome,
            current_root,
            sections[append_path],
            sources.files[append_path],
        )
        if append_path is not None and append_path != current_root
        else set()
    )
    current_copies = (
        {digest_payload(section.content) for section in sections[current_copy]}
        if not copy_confirmed and copied.copied_lessons
        else set()
    )
    current_lessons = _verified_append_lessons(
        outcome, current_root, sections[current_root], sources.files.get(current_root)
    )
    current_root_digests = (
        {digest_payload(section.content) for section in sections[current_root]}
        if final_root is not None and final_root.repaired_lessons and not root_confirmed
        else set()
    )
    root_path = memory_root / current_root
    destination = memory_root / current_copy
    duplicates = DuplicateLocations(
        memory_root,
        sections,
        (removed.path, copied.path),
        tuple(moves),
        sources.aliases,
    )
    proposals = []
    for proposal in outcome.proposals:
        if proposal.proposal_id not in append.proposals:
            proposals.append(proposal)
            continue
        moved = proposal.proposal_id in copied.proposals
        locations = []
        if proposal.proposal_id in current_lessons or (
            not moved
            and final_root is not None
            and (
                root_confirmed
                or final_root.repaired_lessons.get(proposal.proposal_id)
                in current_root_digests
            )
        ):
            locations.append(str(root_path))
        elif append_path is not None and (
            append_path == current_root or proposal.proposal_id in renamed_lessons
        ):
            locations.append(str(memory_root / append_path))
        if moved and (
            copy_confirmed
            or copied.copied_lessons.get(proposal.proposal_id) in current_copies
        ):
            locations.append(str(destination))
        proposals.append(
            record_save_observation(
                proposal, tuple(dict.fromkeys(locations)), append.observed
            )
        )
    updated = outcome.model_copy(
        update={
            "proposals": tuple(proposals),
            "organization_status": "succeeded" if finished else "unconfirmed",
            "organization_reason": ""
            if finished
            else (
                "Interrupted move. From the checkout root, inspect "
                f"{MEMORY_ROOT}/{sources.current_path(removed.path)} "
                f"and {MEMORY_ROOT}/{current_copy}."
            ),
        }
    )
    return duplicates.verify_outcome(updated)

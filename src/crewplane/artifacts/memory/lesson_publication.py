"""Prepare revision-bound publications and reconcile their independent outcomes."""

from dataclasses import dataclass, replace
from itertools import chain, combinations
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from crewplane.core.memory.learning import LearningOutcome, Proposal
from crewplane.core.memory.lesson_comparison import PreparedWrite, SectionRevision
from crewplane.core.memory.markdown import SectionBudgetExceeded
from crewplane.core.memory.models import digest_payload
from crewplane.core.memory.project import MEMORY_ROOT
from crewplane.core.memory.proposal_batch_classifier import ProposalBatchClassifier
from crewplane.core.memory.sections import MarkdownSection

from .lesson_revision import FileRevision, render_revision
from .lesson_update import verify_update
from .organizer_links import verify_new_links, verify_revision_anchors
from .permissions import (
    Permission,
    PermissionChanged,
    PermissionObservation,
    permission_scope,
    valid_topic,
)
from .publication_append_evidence import same_lesson_evidence
from .publication_io import (
    CapacityExceeded,
    SnapshotMismatch,
    UnsafeAppend,
    validate_corpus,
)
from .publication_journal import Operation, WriteJournal
from .publication_locations import (
    PublicationLocations,
    PublicationView,
    publication_sources,
    report_paths,
)
from .publication_recovery import (
    finish_pending,
    interrupted_move_reason,
    record_save_observation,
)
from .snapshot import SourceFile, SourceSnapshot

if TYPE_CHECKING:
    from crewplane.core.memory.lesson_matcher import LessonMatcher

    from .publication_locations import PublicationSources

type _Rejection = Literal[
    "capacity_limit",
    "unsafe_markdown_append",
    "replacement_proof_or_scope_changed",
    "prepared_file_changed",
    "replacement_would_duplicate_rule",
    "missing_or_unsafe_link_target",
]


@dataclass(frozen=True)
class PreparedPublication:
    """Screened outcome, ordered writes, file payloads, proposal results and lost grants."""

    outcome: LearningOutcome
    operations: tuple[Operation, ...]
    payloads: dict[str, bytes]
    results: dict[str, MarkdownSection]
    lost_issuance_ids: frozenset[str] = frozenset()


def _check_revision(
    baseline: SourceSnapshot,
    revision: FileRevision,
    proposals: dict[str, Proposal],
    matcher: "LessonMatcher",
    files: dict[str, bytes],
) -> _Rejection | None:
    for key, index in revision.positions.items():
        target = proposals[key].target
        revised = revision.sections[index]
        if any(
            target is None or section.identity != target.section_id
            for section in baseline.lesson_matcher.find_equivalent_copies(revised)
        ):
            return "replacement_would_duplicate_rule"
        if len(matcher.find_equivalent_copies(revised)) != 1:
            return "replacement_would_duplicate_rule"
    try:
        revised_sections = {
            i: revision.sections[i] for i in revision.positions.values()
        }
        verify_new_links(baseline, files, revised_sections)
        verify_revision_anchors(
            baseline, files, revision.operation.path, revised_sections
        )
    except ValueError:
        return "missing_or_unsafe_link_target"
    return None


def _check_prefix(
    baseline: SourceSnapshot,
    prefix: tuple[FileRevision, ...],
    proposals: dict[str, Proposal],
) -> _Rejection | None:
    files = {f.path: f.data for f in baseline.files}
    parsed = baseline.sections_by_path.copy()
    for revision in prefix:
        path = revision.operation.path
        files[path] = revision.data
        parsed[path] = revision.sections
    try:
        validate_corpus(files, parsed)
    except CapacityExceeded:
        return "capacity_limit"
    matcher = baseline.matcher_for(tuple(chain.from_iterable(parsed.values())))
    for revision in prefix:
        if failure := _check_revision(baseline, revision, proposals, matcher, files):
            return failure
    return None


def _safe_order(
    baseline: SourceSnapshot,
    revisions: tuple[FileRevision, ...],
    proposals: dict[str, Proposal],
) -> tuple[FileRevision, ...] | _Rejection:
    # Each subset has one resulting corpus, regardless of the order used to reach it.
    rejected: set[frozenset[str]] = set()
    failures: dict[frozenset[str], _Rejection] = {}

    def visit(prefix: tuple[FileRevision, ...]) -> tuple[FileRevision, ...]:
        if len(prefix) == len(revisions):
            return prefix
        used = {r.operation.path for r in prefix}
        for revision in revisions:
            path = revision.operation.path
            state = frozenset(used | {path})
            if path in used or state in rejected:
                continue
            candidate = (*prefix, revision)
            if failure := _check_prefix(baseline, candidate, proposals):
                failures[state] = failure
            elif ordered := visit(candidate):
                return ordered
            rejected.add(state)
        return ()

    if ordered := visit(()):
        return ordered
    # Prefer the complete candidate over failures in shorter intermediate prefixes.
    return failures[max(failures, key=len)]


def _file_candidate(
    baseline: SourceSnapshot,
    path: str,
    group: tuple[Proposal, ...],
    recorded: tuple[PreparedWrite, ...],
) -> FileRevision | _Rejection:
    try:
        revision = render_revision(baseline, path, group)
    except (CapacityExceeded, SectionBudgetExceeded):
        return "capacity_limit"
    except UnsafeAppend:
        return "unsafe_markdown_append"
    except ValueError:
        return "replacement_proof_or_scope_changed"
    if recorded and revision.fingerprint not in recorded:
        return "prepared_file_changed"
    return revision


type _RevisionCache = dict[str, tuple[tuple[str, ...], FileRevision | _Rejection]]


def _evaluate_subset(
    baseline: SourceSnapshot,
    subset: tuple[Proposal, ...],
    recorded: tuple[PreparedWrite, ...],
    cache: _RevisionCache,
) -> tuple[FileRevision, ...] | _Rejection:
    groups: dict[str, list[Proposal]] = {}
    for proposal in subset:
        path = proposal.target.path if proposal.target else baseline.root_path
        groups.setdefault(path, []).append(proposal)

    revisions = []
    for path, group in sorted(groups.items()):
        keys = tuple(p.proposal_id for p in group)
        if path not in cache or cache[path][0] != keys:
            cache[path] = keys, _file_candidate(baseline, path, tuple(group), recorded)
        result = cache[path][1]
        if isinstance(result, str):
            return result
        revisions.append(result)
    return _safe_order(baseline, tuple(revisions), {p.proposal_id: p for p in subset})


def _select_revisions(
    baseline: SourceSnapshot,
    pending: tuple[Proposal, ...],
    recorded: tuple[PreparedWrite, ...],
) -> tuple[tuple[FileRevision, ...], dict[str, _Rejection]]:
    # At most five proposals. Keep only one parsed candidate per file.
    cache: _RevisionCache = {}
    rejected: dict[frozenset[str], _Rejection] = {}
    subsets = chain.from_iterable(
        combinations(pending, size) for size in range(len(pending), 0, -1)
    )
    for subset in subsets:
        ids = frozenset(p.proposal_id for p in subset)
        result = _evaluate_subset(baseline, subset, recorded, cache)
        if isinstance(result, str):
            rejected[ids] = result
            continue
        selected, accepted = result, ids
        break
    else:
        selected, accepted = (), frozenset()

    # Every single extension of the largest safe subset was already tried.
    return selected, {
        p.proposal_id: rejected[accepted | {p.proposal_id}]
        for p in pending
        if p.proposal_id not in accepted
    }


def _prepared_locations(
    baseline: SourceSnapshot, outcome: LearningOutcome
) -> LearningOutcome:
    if not any(p.disposition == "duplicate" for p in outcome.proposals):
        return outcome
    linked = outcome.with_duplicate_locations(baseline.lesson_matcher)
    # Classification and screening can both assign a location to a group
    # containing qualified and unqualified advice. Verify each direct claim.
    locations = PublicationLocations(
        baseline.project_root / MEMORY_ROOT,
        baseline.sections_by_path,
        aliases=baseline.root_aliases,
        resolve_alias=baseline.link_target_uri,
    )
    proposals = tuple(
        locations.verify(p) if p.disposition == "duplicate" else p
        for p in linked.proposals
    )
    return linked.model_copy(update={"proposals": proposals})


def _screen_update(
    baseline: SourceSnapshot, proposal: Proposal, permissions: dict[str, Permission]
) -> Proposal:
    try:
        target = verify_update(baseline, proposal, permissions)
    except (OSError, ValueError):
        return proposal.unsaved("replacement_proof_or_scope_changed")
    matcher = baseline.matcher_for((target,))
    if matcher.find_matching_advice(proposal.source_path, proposal.markdown):
        return proposal.already_present(proposal.intended_path)
    copies = baseline.lesson_matcher.find_equivalent_copies(target)
    if len(copies) > 1:
        return proposal.model_copy(
            update={
                "disposition": "unsaved",
                "reason": "multiple_live_copies",
                "conflicting_sections": tuple(
                    SectionRevision.capture(s) for s in copies
                ),
            }
        )
    return proposal


def _screen_proposals(
    baseline: SourceSnapshot,
    outcome: LearningOutcome,
    permissions: dict[str, Permission],
) -> tuple[Proposal, ...]:
    proposals = ProposalBatchClassifier(baseline.lesson_matcher).recheck_publication(
        outcome.proposals
    )
    proposals = tuple(
        _screen_update(baseline, p, permissions)
        if p.disposition == "pending" and p.operation == "update"
        else p
        for p in proposals
    )
    return tuple(
        p.unsaved("invalid_filing_topic")
        if p.disposition == "pending" and not valid_topic(p.topic)
        else p
        for p in proposals
    )


def _prepare_current(
    baseline: SourceSnapshot,
    outcome: LearningOutcome,
    permissions: dict[str, Permission],
    losses: frozenset[str],
) -> PreparedPublication:
    proposals = _screen_proposals(baseline, outcome, permissions)
    pending = tuple(p for p in proposals if p.disposition == "pending")
    ordered, failures = _select_revisions(baseline, pending, outcome.writes)
    prepared = outcome.model_copy(
        update={
            "proposals": tuple(
                p.unsaved(failures[p.proposal_id])
                if p.disposition == "pending" and p.proposal_id in failures
                else p
                for p in proposals
            ),
            "writes": tuple(r.fingerprint for r in ordered),
        }
    )
    return PreparedPublication(
        _prepared_locations(baseline, prepared),
        tuple(r.operation for r in ordered),
        {r.operation.path: r.data for r in ordered},
        {key: r.sections[index] for r in ordered for key, index in r.positions.items()},
        losses,
    )


def prepare_publication(
    baseline: SourceSnapshot,
    outcome: LearningOutcome,
    permissions: dict[str, Permission] | None = None,
) -> PreparedPublication:
    """Verify targets against the original corpus and prepare one revision per file."""
    if permissions is not None:
        return _prepare_current(baseline, outcome, permissions, frozenset())

    observation = PermissionObservation.capture(baseline.project_root)
    current = observation.snapshot
    if permission_scope(current) != permission_scope(baseline):
        raise SnapshotMismatch(current)
    if observation.matching is None:
        raise PermissionChanged("Cannot read current permissions.")
    losses = observation.lost_issuance_ids
    if current.snapshot_id != baseline.snapshot_id:
        stale = finish_pending(outcome, "unsaved", "source_changed")
        return PreparedPublication(stale, (), {}, {}, losses)
    return _prepare_current(current, outcome, observation.matching, losses)


def advance_snapshot(
    baseline: SourceSnapshot, operation: Operation, data: bytes
) -> SourceSnapshot:
    """Return a new path-sorted snapshot with the confirmed bytes and operation digest."""
    files = {f.path: f for f in baseline.files}
    files[operation.path] = SourceFile(operation.path, data, operation.after)
    return replace(baseline, files=tuple(files[path] for path in sorted(files)))


def _confirmed_location(
    proposal_id: str,
    located: tuple[Operation, str],
    sources: "PublicationSources",
    inventory: PublicationLocations,
) -> str | None:
    operation, path = located
    file = sources.files.get(path)
    if file is None:
        return None
    digest = (
        operation.section_digests.get(proposal_id)
        or operation.copied_lessons.get(proposal_id)
        or operation.repaired_lessons.get(proposal_id)
    )
    original_path = sources.current_path(operation.path)
    if (file.sha256 == operation.after or operation.observed) and any(
        digest_payload(section.content) == digest
        and (
            path == original_path
            or same_lesson_evidence(original_path, path, section.content)
        )
        for section in inventory.sections.get(path, ())
    ):
        return str(sources.memory_root / file.path)
    return None


def _reconcile_proposal(
    proposal: Proposal,
    located: list[tuple[Operation, str]],
    sources: "PublicationSources",
    inventory: PublicationLocations,
) -> Proposal:
    operations = [
        (op, path)
        for op, path in located
        if proposal.proposal_id in op.proposals
        or proposal.proposal_id in op.repaired_lessons
    ]
    if not operations or proposal.disposition not in {
        "pending",
        "saved",
        "save_unconfirmed",
    }:
        return proposal
    observed = (
        any(op.observed for op, _ in operations) or proposal.disposition == "saved"
    )
    locations = []
    for entry in operations:
        location = _confirmed_location(proposal.proposal_id, entry, sources, inventory)
        if location is not None:
            locations.append(location)
    first, _ = operations[0]
    if not observed and not locations and sources.matches_original(first):
        return proposal.unsaved("original_fingerprint_confirmed")
    return record_save_observation(proposal, tuple(dict.fromkeys(locations)), observed)


def reconcile_publications(
    outcome: LearningOutcome,
    project: Path,
    journal: WriteJournal,
    current: PublicationView | None = None,
) -> LearningOutcome:
    """Distinguish never-written bytes, confirmed writes, and genuinely ambiguous state."""
    if (
        journal.identity != outcome.identity
        or journal.baseline_id != outcome.baseline_id
    ):
        raise ValueError("Publication identity differs from the learning attempt.")
    paths = tuple(dict.fromkeys(op.path for op in journal.operations))
    reported = report_paths(outcome, project / MEMORY_ROOT)
    paths += tuple(sorted(reported.difference(paths)))
    sources = publication_sources(
        project, journal.checkout, journal.directory, paths, current
    )
    located = [(op, sources.operation_path(op)) for op in journal.operations]
    parsed = sources.sections_at(reported | {path for _, path in located})
    inventory = PublicationLocations(
        sources.memory_root,
        parsed,
        relocations={op.path: path for op, path in located if op.path != path},
        operations=journal.operations,
        aliases=sources.aliases,
        resolve_alias=sources.resolve_alias,
    )
    proposals = tuple(
        _reconcile_proposal(proposal, located, sources, inventory)
        for proposal in outcome.proposals
    )
    recovered = inventory.verify_outcome(
        outcome.model_copy(update={"proposals": proposals})
    )
    return _reconcile_moves(recovered, sources, journal)


def _reconcile_moves(
    recovered: LearningOutcome, sources: "PublicationSources", journal: WriteJournal
) -> LearningOutcome:
    moves = {
        op.path: op
        for op in journal.operations
        if op.stage in {"copy", "links", "remove"}
    }
    if not moves:
        return recovered
    finished = all(
        sources.manifest.get(sources.current_path(path)) == op.after
        for path, op in moves.items()
    )
    return recovered.model_copy(
        update={
            "organization_status": "succeeded" if finished else "unconfirmed",
            "organization_reason": ""
            if finished
            else interrupted_move_reason(sources, journal),
        }
    )

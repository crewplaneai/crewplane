"""Prepare revision-bound publications and reconcile their independent outcomes."""

import hashlib
from dataclasses import dataclass, replace
from itertools import chain, combinations
from pathlib import Path

from crewplane.core.memory.learning import LearningOutcome, Proposal
from crewplane.core.memory.lesson_comparison import (
    PreparedWrite,
    SectionRevision,
)
from crewplane.core.memory.markdown import SectionBudgetExceeded
from crewplane.core.memory.models import digest_payload
from crewplane.core.memory.project import MEMORY_ROOT
from crewplane.core.memory.proposal_batch_classifier import ProposalBatchClassifier
from crewplane.core.memory.sections import MarkdownSection

from .lesson_update import replace_sections, verify_update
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
from .publication_recovery import finish_pending
from .snapshot import SourceFile, SourceSnapshot


@dataclass(frozen=True)
class PreparedPublication:
    outcome: LearningOutcome
    operations: tuple[Operation, ...]
    payloads: dict[str, bytes]
    results: dict[str, MarkdownSection]
    lost_issuance_ids: frozenset[str] = frozenset()


@dataclass(frozen=True)
class _Revision:
    operation: Operation
    data: bytes
    sections: tuple[MarkdownSection, ...]
    positions: dict[str, int]

    @property
    def fingerprint(self) -> PreparedWrite:
        op = self.operation
        return PreparedWrite(
            path=op.path, before=op.before, after=op.after, proposal_ids=op.proposals
        )


def _screen_update(
    baseline: SourceSnapshot, proposal: Proposal, permissions: dict[str, Permission]
) -> Proposal:
    try:
        target = verify_update(baseline, proposal, permissions)
    except (OSError, ValueError):
        return proposal.unsaved("replacement_proof_or_scope_changed")
    matcher = replace(baseline.lesson_matcher, sections=(target,))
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


def _render_file(
    baseline: SourceSnapshot, path: str, group: tuple[Proposal, ...]
) -> _Revision:
    from .lesson_append import screen_append

    original = next((f for f in baseline.files if f.path == path), None)
    data = original.data if original else b""
    sections = baseline.sections_by_path.get(path, ())
    positions = {s.identity: i for i, s in enumerate(sections)}
    updates = {positions[p.target.section_id]: p for p in group if p.target}
    if updates:
        data, sections = replace_sections(path, data, sections, updates)
    indexes = {p.proposal_id: i for i, p in updates.items()}
    additions = tuple(p for p in group if p.operation == "add")
    if additions:
        if any(
            Path(p.intended_path) != baseline.project_root / MEMORY_ROOT / path
            for p in additions
        ):
            raise UnsafeAppend("The addition does not target the memory root.")
        indexes.update(
            (p.proposal_id, i) for i, p in enumerate(additions, len(sections))
        )
        data, sections = screen_append(path, data, sections, additions)
    operation = Operation(
        path=path,
        before=original.sha256 if original else None,
        after=hashlib.sha256(data).hexdigest(),
        proposals=tuple(p.proposal_id for p in group),
        stage="update" if updates else "append",
        section_digests={
            key: digest_payload(sections[i].content) for key, i in indexes.items()
        },
    )
    return _Revision(operation, data, sections, indexes)


def _check_prefix(
    baseline: SourceSnapshot,
    prefix: tuple[_Revision, ...],
    proposals: dict[str, Proposal],
) -> str | None:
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
    matcher = replace(
        baseline.lesson_matcher, sections=tuple(chain.from_iterable(parsed.values()))
    )
    for revision in prefix:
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


def _safe_order(
    baseline: SourceSnapshot,
    revisions: tuple[_Revision, ...],
    proposals: dict[str, Proposal],
) -> tuple[_Revision, ...] | str:
    # Each subset has one resulting corpus, regardless of the order used to reach it.
    rejected: set[frozenset[str]] = set()
    failures: dict[frozenset[str], str] = {}

    def visit(prefix: tuple[_Revision, ...]) -> tuple[_Revision, ...]:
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
) -> _Revision | str:
    try:
        revision = _render_file(baseline, path, group)
    except (CapacityExceeded, SectionBudgetExceeded):
        return "capacity_limit"
    except UnsafeAppend:
        return "unsafe_markdown_append"
    except ValueError:
        return "replacement_proof_or_scope_changed"
    if recorded and revision.fingerprint not in recorded:
        return "prepared_file_changed"
    return revision


def _select_revisions(
    baseline: SourceSnapshot,
    pending: tuple[Proposal, ...],
    recorded: tuple[PreparedWrite, ...],
) -> tuple[tuple[_Revision, ...], dict[str, str]]:
    by_id = {p.proposal_id: p for p in pending}
    cache: dict[str, tuple[tuple[str, ...], _Revision | str]] = {}
    rejected: dict[frozenset[str], str] = {}
    selected: tuple[_Revision, ...] = ()
    # At most five proposals. Prefer the largest safe subset and keep only one
    # parsed candidate per file, even if many subsets exceed the corpus limits.
    for size in range(len(pending), 0, -1):
        for subset in combinations(pending, size):
            groups: dict[str, list[Proposal]] = {}
            for proposal in subset:
                path = proposal.target.path if proposal.target else baseline.root_path
                groups.setdefault(path, []).append(proposal)
            revisions = []
            ids = frozenset(p.proposal_id for p in subset)
            for path, group in sorted(groups.items()):
                keys = tuple(p.proposal_id for p in group)
                if path not in cache or cache[path][0] != keys:
                    cache[path] = (
                        keys,
                        _file_candidate(baseline, path, tuple(group), recorded),
                    )
                result = cache[path][1]
                if isinstance(result, str):
                    rejected[ids] = result
                    break
                revisions.append(result)
            else:
                order = _safe_order(baseline, tuple(revisions), by_id)
                if isinstance(order, str):
                    rejected[ids] = order
                    continue
                selected = order
                break
        if selected:
            break

    # Every single extension of the largest safe subset was already tried.
    accepted = frozenset(key for revision in selected for key in revision.positions)
    return selected, {
        key: rejected[accepted | {key}] for key in by_id if key not in accepted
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


def prepare_publication(
    baseline: SourceSnapshot,
    outcome: LearningOutcome,
    permissions: dict[str, Permission] | None = None,
) -> PreparedPublication:
    """Verify targets against the original corpus and prepare one revision per file."""
    losses: frozenset[str] = frozenset()
    if permissions is None:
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
        baseline = current
        permissions = observation.matching

    proposals = ProposalBatchClassifier(baseline.lesson_matcher).recheck_publication(
        outcome.proposals
    )
    proposals = tuple(
        _screen_update(baseline, p, permissions)
        if p.disposition == "pending" and p.operation == "update"
        else p
        for p in proposals
    )
    proposals = tuple(
        p.unsaved("invalid_filing_topic")
        if p.disposition == "pending" and not valid_topic(p.topic)
        else p
        for p in proposals
    )
    pending = tuple(p for p in proposals if p.disposition == "pending")
    ordered, failures = _select_revisions(baseline, pending, outcome.writes)
    accepted = {key for revision in ordered for key in revision.operation.proposals}
    prepared = outcome.model_copy(
        update={
            "proposals": tuple(
                p.unsaved(failures[p.proposal_id])
                if p.disposition == "pending" and p.proposal_id not in accepted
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


def advance_snapshot(
    baseline: SourceSnapshot, operation: Operation, data: bytes
) -> SourceSnapshot:
    files = {f.path: f for f in baseline.files}
    files[operation.path] = SourceFile(operation.path, data, operation.after)
    return replace(baseline, files=tuple(files[path] for path in sorted(files)))


def reconcile_publications(
    outcome: LearningOutcome,
    project: Path,
    journal: WriteJournal,
    current: PublicationView | None = None,
) -> LearningOutcome:
    """Distinguish never-written bytes, confirmed writes, and genuinely ambiguous state."""
    from .publication_recovery import interrupted_move_reason, record_save_observation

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
    proposals = []
    for proposal in outcome.proposals:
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
            proposals.append(proposal)
            continue
        locations = []
        observed = (
            any(op.observed for op, _ in operations) or proposal.disposition == "saved"
        )
        for operation, path in operations:
            file = sources.files.get(path)
            if file is None:
                continue
            digest = (
                operation.section_digests.get(proposal.proposal_id)
                or operation.copied_lessons.get(proposal.proposal_id)
                or operation.repaired_lessons.get(proposal.proposal_id)
            )
            original_path = sources.current_path(operation.path)
            if (file.sha256 == operation.after or operation.observed) and any(
                digest_payload(section.content) == digest
                and (
                    path == original_path
                    or same_lesson_evidence(original_path, path, section.content)
                )
                for section in parsed.get(path, ())
            ):
                locations.append(str(sources.memory_root / file.path))
        first, _ = operations[0]
        if not observed and not locations and sources.matches_original(first):
            proposal = proposal.unsaved("original_fingerprint_confirmed")
        else:
            proposal = record_save_observation(
                proposal, tuple(dict.fromkeys(locations)), observed
            )
        proposals.append(proposal)
    recovered = inventory.verify_outcome(
        outcome.model_copy(update={"proposals": tuple(proposals)})
    )
    moves = {
        op.path: op
        for op in journal.operations
        if op.stage in {"copy", "links", "remove"}
    }
    if moves:
        finished = all(
            sources.manifest.get(sources.current_path(path)) == op.after
            for path, op in moves.items()
        )
        recovered = recovered.model_copy(
            update={
                "organization_status": "succeeded" if finished else "unconfirmed",
                "organization_reason": ""
                if finished
                else interrupted_move_reason(sources, journal),
            }
        )
    return recovered

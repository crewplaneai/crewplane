"""Move complete, verified Markdown sections with copy-before-removal publication."""

import hashlib
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from itertools import chain
from pathlib import Path
from typing import Literal

from crewplane.core.memory.learning import LearningOutcome
from crewplane.core.memory.lesson_comparison import revision_digest
from crewplane.core.memory.models import digest_payload
from crewplane.core.memory.project import MEMORY_ROOT
from crewplane.core.memory.sections import MarkdownSection

from .io import complete_memory_io
from .lesson_metadata import verified_section_topics
from .lesson_publication import reconcile_publications
from .organizer_links import FindMovedTarget, rewrite_links
from .organizer_plan import Move, choose_move, plan_move
from .permission_session import (
    PermissionSession,
    RetirementFailed,
    RevocationFailed,
    report_unretired_losses,
)
from .permissions import (
    Permission,
    PermissionChanged,
    PermissionObservation,
    permission_scope,
)
from .publication_io import (
    LearningDisabled,
    publish_operation,
    validate_corpus,
    verified_snapshot,
    writer_lock,
)
from .publication_journal import (
    Operation,
    WriteJournal,
    read_journal,
    write_journal,
)
from .publication_locations import (
    PublicationLocations,
    PublicationView,
    confirmed_append_path,
    duplicate_path,
)
from .publication_recovery import (
    reconcile_append,
    verify_append_locations,
)
from .snapshot import SourceFile, SourceSnapshot

type Revision = tuple[str, str]
type _SectionInventory = dict[str, tuple[MarkdownSection, ...]]


@dataclass(frozen=True)
class _PreparedMove:
    replacements: dict[str, bytes]
    operations: tuple[Operation, ...]
    sections: _SectionInventory
    moved_proposal_ids: tuple[str, ...]
    rewrites: dict[Revision, str]


@dataclass(frozen=True)
class _ReadyToOrganize:
    snapshot: SourceSnapshot
    locations: PublicationLocations
    journal: WriteJournal
    deferred: LearningOutcome | None
    lost_issuance_ids: frozenset[str]

    def permission_failure(
        self,
        outcome: LearningOutcome,
        issue: Literal["unavailable", "retirement_failed", "revocation_failed"],
    ) -> LearningOutcome:
        deferred = self.deferred or _defer_organization(
            self.locations.verify_outcome(outcome)
        )
        if issue == "retirement_failed":
            return deferred.model_copy(update={"permission_retirement_failed": True})
        return deferred.model_copy(update={"permission_issue": issue})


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
    return {
        revision: digest
        for path, previous in before.items()
        if previous != after[path]
        for revision, digest in _rewritten_sections(
            path,
            previous,
            after[path],
            removed if path == move.source else set(),
            find_moved,
        ).items()
    }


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
        original_digest = proposal.equivalent_section_digest
        if original_digest is None:
            matcher = replace(snapshot.lesson_matcher, sections=before.get(path, ()))
            matches = matcher.find_matching_advice(
                proposal.source_path, proposal.markdown
            )
            if len(matches) != 1:
                continue
            original_digest = digest_payload(matches[0].content)
        if digest := rewrites.get((path, original_digest)):
            repairs[path][proposal.proposal_id] = digest
    return repairs


def _moved_lesson_evidence(
    move: Move,
    destination: tuple[MarkdownSection, ...],
    current_proposals: dict[str, str],
) -> tuple[dict[str, str], dict[str, str]]:
    current_ids = {digest: key for key, digest in current_proposals.items()}
    copied = {}
    removed = {}
    for original, revised in zip(
        move.sections, destination[-len(move.sections) :], strict=True
    ):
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


def _prepare_move(
    snapshot: SourceSnapshot,
    outcome: LearningOutcome,
    move: Move,
    original_sections: _SectionInventory,
    journal: WriteJournal,
) -> _PreparedMove:
    memory_root = snapshot.project_root / MEMORY_ROOT
    saved = {p.proposal_id: p for p in outcome.proposals if p.disposition == "saved"}
    published_digests = {
        (op.path, key): digest
        for op in journal.operations
        for key, digest in op.section_digests.items()
        if key in saved and str(memory_root / op.path) in saved[key].actual_paths
    }
    proposed_sections: _SectionInventory = {}
    replacements, find_moved = plan_move(
        snapshot, move, original_sections, proposed_sections
    )
    manifest = dict(snapshot.manifest)
    moved_digests = {digest_payload(section.content) for section in move.sections}
    moved_proposals = {
        key: digest
        for (path, key), digest in published_digests.items()
        if path == move.source and digest in moved_digests
    }
    moved_proposal_ids = tuple(moved_proposals)
    operations = _move_operations(move, replacements, manifest, moved_proposal_ids)
    parsed = _validate_intermediate_corpora(
        snapshot, original_sections, proposed_sections, replacements, operations
    )
    rewrites = _move_link_rewrites(move, original_sections, parsed, find_moved)
    repairs = _repaired_lesson_digests(
        snapshot,
        outcome,
        original_sections,
        parsed,
        rewrites,
        published_digests,
    )
    copied_digests, removed_lessons = _moved_lesson_evidence(
        move,
        parsed[move.destination],
        moved_proposals,
    )
    operations = tuple(
        op.model_copy(
            update={
                "repaired_lessons": repairs.get(op.path, {}),
                "copied_lessons": copied_digests if op.stage == "copy" else {},
                "removed_lessons": removed_lessons if op.stage == "remove" else {},
            }
        )
        for op in operations
    )
    return _PreparedMove(replacements, operations, parsed, moved_proposal_ids, rewrites)


def _publish_move(
    fd: int,
    snapshot: SourceSnapshot,
    result_dir: Path,
    journal: WriteJournal,
    prepared: _PreparedMove,
    check_authority: Callable[[], None],
) -> tuple[SourceSnapshot, WriteJournal]:
    operations = prepared.operations
    completed = list(journal.operations)
    write_journal(
        result_dir, journal.model_copy(update={"operations": (*completed, *operations)})
    )
    expected = snapshot
    for index, operation in enumerate(operations):
        payload = prepared.replacements[operation.path]
        publish_operation(fd, expected, operation, payload, check_authority)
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
    return expected, journal.model_copy(update={"operations": tuple(completed)})


def _confirmed_move_outcome(
    snapshot: SourceSnapshot,
    outcome: LearningOutcome,
    move: Move,
    prepared: _PreparedMove,
) -> LearningOutcome:
    memory_root = snapshot.project_root / MEMORY_ROOT
    destination = memory_root / move.destination
    locations = PublicationLocations(
        memory_root,
        prepared.sections,
        relocations={move.source: move.destination},
        operations=prepared.operations,
        aliases=snapshot.root_aliases,
        rewrites=prepared.rewrites,
        resolve_alias=snapshot.link_target_uri,
    )
    updated = outcome.model_copy(
        update={
            "organization_status": "succeeded",
            "proposals": tuple(
                p.model_copy(
                    update={
                        "actual_paths": (str(destination),),
                        "last_confirmed_paths": (str(destination),),
                    }
                )
                if p.proposal_id in prepared.moved_proposal_ids
                else p
                for p in outcome.proposals
            ),
        }
    )
    return locations.verify_outcome(updated)


def _transfers(
    snapshot: SourceSnapshot,
    move: Move,
    prepared: _PreparedMove,
    permissions: dict[str, Permission],
    attempt: str,
) -> dict[Permission, Permission]:
    """Pair moved sections by append order and retained sections by source order."""
    final = replace(
        snapshot.lesson_matcher,
        sections=tuple(chain.from_iterable(prepared.sections.values())),
    )
    moved = dict(
        zip(
            (section.identity for section in move.sections),
            prepared.sections[move.destination][-len(move.sections) :],
            strict=True,
        )
    )
    transfers = {}
    for path, previous in snapshot.sections_by_path.items():
        retained = iter(prepared.sections[path])
        for original in previous:
            updated = moved.get(original.identity)
            if updated is None:
                updated = next(retained, None)
                if updated is None:
                    raise ValueError("Filing would remove an unrelated lesson.")
                if revision_digest(original) == revision_digest(updated):
                    continue
                # The plan verifies retained context before repairing document links.
                # A prose-only repair changes the revision without changing the bullet.
                if original.content != updated.content:
                    key = (path, digest_payload(original.content))
                    if prepared.rewrites.get(key) != digest_payload(updated.content):
                        raise ValueError("Filing would change unrelated guidance.")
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


@dataclass
class _Filing:
    """Keep the confirmed save, attempted move and its evidence together."""

    ready: _ReadyToOrganize
    session: PermissionSession
    journal: WriteJournal
    outcome: LearningOutcome
    revoked_move: Move | None = None

    def publish(
        self, fd: int, result_dir: Path, permissions: dict[str, Permission]
    ) -> LearningOutcome:
        if self.ready.deferred is not None:
            return self.ready.deferred
        snapshot = self.session.snapshot
        locations = self.ready.locations
        topics = verified_section_topics(snapshot, permissions)
        move = choose_move(snapshot, locations.sections, snapshot.root_path, topics)
        if move is None:
            return locations.verify_outcome(self.outcome)
        prepared = _prepare_move(
            snapshot, self.outcome, move, locations.sections, self.journal
        )
        transfers = _transfers(
            snapshot, move, prepared, permissions, self.outcome.identity.attempt_id
        )
        try:
            self.session.revoke(
                {entry.issuance_id for entry in transfers}, self.session.authorize
            )
        except RevocationFailed:
            return self.ready.permission_failure(self.outcome, "revocation_failed")
        except PermissionChanged:
            return self.ready.permission_failure(self.outcome, "unavailable")

        self.revoked_move = move
        expected, self.journal = _publish_move(
            fd, snapshot, result_dir, self.journal, prepared, self.session.authorize
        )
        verified = verified_snapshot(expected)
        confirmed = _confirmed_move_outcome(verified, self.outcome, move, prepared)
        if issue := self.session.grant(verified, tuple(transfers.values())):
            confirmed = confirmed.model_copy(update={"permission_issue": issue})
        return confirmed

    def refresh_locations(self, outcome: LearningOutcome) -> LearningOutcome:
        try:
            refreshed = reconcile_publications(
                outcome,
                self.session.snapshot.project_root,
                self.journal,
                self.session.current,
            )
        except (OSError, ValueError):
            return _clear_unverified_locations(
                outcome, self.ready.locations.memory_root
            )
        return outcome.model_copy(update={"proposals": refreshed.proposals})


def _execute(
    fd: int,
    ready: _ReadyToOrganize,
    result_dir: Path,
    outcome: LearningOutcome,
    learning_enabled: Callable[[], bool] | None,
) -> LearningOutcome:
    try:
        session = PermissionSession.open(ready.snapshot, learning_enabled)
    except PermissionChanged:
        deferred = ready.permission_failure(outcome, "unavailable")
        return report_unretired_losses(deferred, ready.lost_issuance_ids)
    verified = session.snapshot
    if verified is not ready.snapshot:
        ready = replace(
            ready,
            snapshot=verified,
            locations=replace(
                ready.locations,
                sections=verified.sections_by_path,
                aliases=verified.root_aliases,
                resolve_alias=verified.link_target_uri,
            ),
        )
    filing = _Filing(ready, session, ready.journal, outcome)
    try:
        with session.publishing(ready.lost_issuance_ids) as permissions:
            if read_journal(result_dir) != ready.journal:
                raise ValueError("Original learning attempt changed.")
            result = filing.publish(fd, result_dir, permissions)
    except RetirementFailed:
        return ready.permission_failure(outcome, "retirement_failed")
    except (OSError, ValueError) as error:
        result = _inspect_interruption(
            outcome,
            verified.project_root,
            result_dir,
            ready.locations.memory_root,
            error,
            filing.revoked_move,
            session.current,
        )
    else:
        if result.permission_issue or session.current != session.snapshot:
            result = filing.refresh_locations(result)
    return session.report(result)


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
    verified = PublicationLocations(memory_root, {}).verify_outcome(outcome)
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
        observation = await complete_memory_io(
            partial(PermissionObservation.capture, project)
        )
        snapshot = observation.snapshot
        memory_root = snapshot.project_root / MEMORY_ROOT
        if (
            journal.identity != outcome.identity
            or journal.baseline_id != outcome.baseline_id
            or permission_scope(snapshot) != permission_scope(journal)
        ):
            raise ValueError("The original publication could not be verified.")
        publications = {
            op.path: op for op in journal.operations if op.stage in {"append", "update"}
        }
        manifest = dict(snapshot.manifest)
        renamed = any(
            confirmed_append_path(manifest, op, True) not in (None, op.path)
            for op in publications.values()
        )
        verified = outcome
        checkout_changed = snapshot.checkout != journal.checkout
        if checkout_changed or any(
            manifest.get(path) != op.after for path, op in publications.items()
        ):
            verified = await complete_memory_io(
                partial(reconcile_append, outcome, project, journal, snapshot)
            )
        root_aliases = snapshot.root_aliases
        parsed = snapshot.sections_by_path
    except (OSError, ValueError):
        return await _recover_preflight(
            outcome, project, memory_root, journal, snapshot
        )
    current = PublicationLocations(
        memory_root,
        parsed,
        aliases=root_aliases,
        resolve_alias=snapshot.link_target_uri,
    )
    deferred = None
    if checkout_changed or renamed or not publications.keys() <= manifest.keys():
        deferred = _defer_organization(verified, renamed=renamed)
    elif any(
        (before.disposition, before.actual_paths)
        != (after.disposition, after.actual_paths)
        for before, after in zip(outcome.proposals, verified.proposals, strict=True)
    ):
        deferred = _defer_organization(current.verify_outcome(verified))
    return _ReadyToOrganize(
        snapshot, current, journal, deferred, observation.lost_issuance_ids
    )


def _inspect_interruption(
    outcome: LearningOutcome,
    project: Path,
    results: Path,
    memory_root: Path,
    error: OSError | ValueError,
    move: Move | None = None,
    current: PublicationView | None = None,
) -> LearningOutcome:
    if move is not None:
        outcome = outcome.model_copy(update={"permission_issue": "interrupted"})
    try:
        journal = read_journal(results)
        verified = reconcile_append(outcome, project, journal, current)
        moves = tuple(
            op for op in journal.operations if op.stage in {"copy", "links", "remove"}
        )
        if moves and move is None:
            verified = verified.model_copy(update={"permission_issue": "interrupted"})
        if isinstance(error, LearningDisabled):
            observed = any(op.observed for op in moves)
            reason = str(error)
            if observed and verified.organization_reason:
                reason = f"{reason} {verified.organization_reason}"
            return verified.model_copy(
                update={
                    "organization_status": "unconfirmed" if observed else "deferred",
                    "organization_reason": reason,
                }
            )
        if moves:
            return verified
    except (OSError, ValueError):
        verified = _clear_unverified_locations(outcome, memory_root)
    inspection = "Inspect the original and destination files."
    if move is not None:
        inspection = (
            f"From the checkout root, inspect {MEMORY_ROOT}/{move.source} "
            f"and {MEMORY_ROOT}/{move.destination}."
        )
    return verified.model_copy(
        update={
            "organization_status": "failed",
            "organization_reason": (
                f"Organization stopped before all moves could be confirmed. {inspection}"
            ),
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
    try:
        async with writer_lock(ready.snapshot) as fd:
            return await complete_memory_io(
                partial(_execute, fd, ready, results, outcome, learning_enabled)
            )
    except (OSError, ValueError) as error:
        if not isinstance(error, LearningDisabled):
            outcome = report_unretired_losses(outcome, ready.lost_issuance_ids)
        return await complete_memory_io(
            partial(
                _inspect_interruption,
                outcome,
                project,
                results,
                ready.locations.memory_root,
                error,
            )
        )

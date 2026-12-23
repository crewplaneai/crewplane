"""Move complete, verified Markdown sections with copy-before-removal publication."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Literal, Self

from crewplane.core.memory.learning import LearningOutcome
from crewplane.core.memory.project import MEMORY_ROOT

from . import organizer_cancellation as _organizer_cancellation
from . import organizer_move as _organizer_move
from .io import complete_memory_io
from .lesson_metadata import verified_section_topics
from .lesson_publication import advance_snapshot, reconcile_publications
from .organizer_plan import Move, choose_move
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
    verified_snapshot,
    writer_lock,
)
from .publication_journal import WriteJournal, read_journal, write_journal
from .publication_locations import (
    PublicationLocations,
    PublicationView,
    confirmed_append_path,
)
from .publication_recovery import reconcile_append, verify_append_locations
from .snapshot import SourceSnapshot

Revision = _organizer_move.Revision


@dataclass(frozen=True)
class _ReadyToOrganize:
    snapshot: SourceSnapshot
    locations: PublicationLocations
    journal: WriteJournal
    deferred: LearningOutcome | None
    lost_issuance_ids: frozenset[str]

    def with_snapshot(self, snapshot: SourceSnapshot) -> Self:
        if snapshot is self.snapshot:
            return self
        locations = replace(
            self.locations,
            sections=snapshot.sections_by_path,
            aliases=snapshot.root_aliases,
            resolve_alias=snapshot.link_target_uri,
        )
        return replace(self, snapshot=snapshot, locations=locations)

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


def _publish_move(
    fd: int,
    snapshot: SourceSnapshot,
    result_dir: Path,
    journal: WriteJournal,
    prepared: _organizer_move.PreparedMove,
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
        expected = advance_snapshot(expected, operation, payload)
    return expected, journal.model_copy(update={"operations": tuple(completed)})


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
        prepared = _organizer_move.prepare_move(
            snapshot, self.outcome, move, self.journal
        )
        transfers = _organizer_move.permission_transfers(
            snapshot, prepared, permissions, self.outcome.identity.attempt_id
        )
        return self._publish_with_transfers(fd, result_dir, move, prepared, transfers)

    def _publish_with_transfers(
        self,
        fd: int,
        result_dir: Path,
        move: Move,
        prepared: _organizer_move.PreparedMove,
        transfers: dict[Permission, Permission],
    ) -> LearningOutcome:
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
            fd,
            self.session.snapshot,
            result_dir,
            self.journal,
            prepared,
            self.session.authorize,
        )
        verified = verified_snapshot(expected)
        confirmed = prepared.confirmed_outcome(verified, self.outcome, move)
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
    ready = ready.with_snapshot(session.snapshot)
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
            session.snapshot.project_root,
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


def _recover_preflight(
    outcome: LearningOutcome,
    project: Path,
    memory_root: Path,
    journal: WriteJournal | None,
    snapshot: SourceSnapshot | None,
) -> LearningOutcome:
    if journal is None:
        return _defer_organization(_clear_unverified_locations(outcome, memory_root))
    try:
        verified = reconcile_append(outcome, project, journal, snapshot)
    except (OSError, ValueError):
        # Preserve the save, but no current location is trustworthy without evidence.
        verified = _clear_unverified_locations(outcome, memory_root)
    return _defer_organization(verified)


@dataclass(frozen=True)
class _CheckedAppend:
    verified: LearningOutcome
    locations: PublicationLocations
    renamed: bool
    must_defer: bool


def _check_append(
    project: Path,
    outcome: LearningOutcome,
    journal: WriteJournal,
    snapshot: SourceSnapshot,
) -> _CheckedAppend:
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
        verified = reconcile_append(outcome, project, journal, snapshot)
    aliases = snapshot.root_aliases
    locations = PublicationLocations(
        snapshot.project_root / MEMORY_ROOT,
        snapshot.sections_by_path,
        aliases=aliases,
        resolve_alias=snapshot.link_target_uri,
    )
    must_defer = (
        checkout_changed or renamed or not publications.keys() <= manifest.keys()
    )
    return _CheckedAppend(verified, locations, renamed, must_defer)


@dataclass
class _Preflight:
    """Retain observed losses until the locked publication worker takes ownership."""

    observation: PermissionObservation | None = None

    def capture(self, project: Path) -> PermissionObservation:
        # Cancellation drains the worker but discards its return value.
        self.observation = PermissionObservation.capture(project)
        return self.observation

    async def prepare(
        self, project: Path, results: Path, outcome: LearningOutcome
    ) -> _ReadyToOrganize | LearningOutcome:
        journal = None
        snapshot = None
        try:
            journal = await complete_memory_io(partial(read_journal, results))
            observation = await complete_memory_io(partial(self.capture, project))
            snapshot = observation.snapshot
            checked = await complete_memory_io(
                partial(_check_append, project, outcome, journal, snapshot)
            )
        except (OSError, ValueError):
            memory_root = (snapshot.project_root if snapshot else project) / MEMORY_ROOT
            return await complete_memory_io(
                partial(
                    _recover_preflight, outcome, project, memory_root, journal, snapshot
                )
            )

        deferred = None
        if checked.must_defer:
            deferred = _defer_organization(checked.verified, renamed=checked.renamed)
        elif any(
            (before.disposition, before.actual_paths)
            != (after.disposition, after.actual_paths)
            for before, after in zip(
                outcome.proposals, checked.verified.proposals, strict=True
            )
        ):
            verified = await complete_memory_io(
                partial(checked.locations.verify_outcome, checked.verified)
            )
            deferred = _defer_organization(verified)
        return _ReadyToOrganize(
            snapshot,
            checked.locations,
            journal,
            deferred,
            observation.lost_issuance_ids,
        )


def _disabled_outcome(
    verified: LearningOutcome, error: LearningDisabled, observed: bool
) -> LearningOutcome:
    reason = str(error)
    if observed and verified.organization_reason:
        reason = f"{reason} {verified.organization_reason}"
    return verified.model_copy(
        update={
            "organization_status": "unconfirmed" if observed else "deferred",
            "organization_reason": reason,
        }
    )


def _failed_organization(
    verified: LearningOutcome, move: Move | None
) -> LearningOutcome:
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
            return _disabled_outcome(verified, error, any(op.observed for op in moves))
        if moves:
            return verified
    except (OSError, ValueError):
        verified = _clear_unverified_locations(outcome, memory_root)
    return _failed_organization(verified, move)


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
    preflight = _Preflight()
    try:
        ready = await preflight.prepare(project, results, outcome)
        if isinstance(ready, LearningOutcome):
            return ready
        try:
            async with writer_lock(ready.snapshot) as fd:
                # The locked worker now owns retirement, even under cancellation.
                preflight.observation = None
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
    except asyncio.CancelledError as cancelled:
        cleanup_errors = await _organizer_cancellation.retire_cancelled_losses(
            preflight.observation, learning_enabled
        )
        if not cleanup_errors:
            raise
        prior = cancelled.__cause__
        failures = (prior, *cleanup_errors) if prior is not None else cleanup_errors
        if len(failures) == 1:
            raise cancelled from failures[0]
        raise cancelled from BaseExceptionGroup("Filing errors", failures)

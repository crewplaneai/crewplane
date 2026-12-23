"""Guard canonical publications against the full post-run source snapshot."""

import errno
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

from crewplane.core.memory.learning import LearningOutcome, PermissionIssue, Proposal
from crewplane.core.memory.models import digest_payload

from .io import complete_memory_io
from .lesson_publication import (
    PreparedPublication,
    advance_snapshot,
    prepare_publication,
)
from .lesson_update import verify_evidence
from .permission_session import (
    DecisionChanged,
    PermissionSession,
    RetirementFailed,
    RevocationFailed,
    report_unretired_losses,
)
from .permissions import Permission, PermissionChanged
from .publication_io import (
    CapacityExceeded,
    LearningDisabled,
    UnsafeAppend,
    publish_operation,
    writer_lock,
)
from .publication_journal import Operation, WriteJournal, write_journal
from .publication_recovery import (
    finish_pending,
    reconcile_append,
    verify_append_locations,
)
from .snapshot import SourceChanged, SourceSnapshot, SourceUnavailable

_STORAGE_FULL_ERRNOS = {errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)}


def _write_failure_reason(error: OSError | ValueError) -> str | None:
    if isinstance(error, PermissionError):
        return "permission_denied"
    if isinstance(error, OSError) and error.errno in _STORAGE_FULL_ERRNOS:
        return "storage_full"
    return None


def _write_plan(result_dir: Path, journal: WriteJournal) -> str | None:
    try:
        write_journal(result_dir, journal)
    except OSError as error:
        return _write_failure_reason(error) or "journal_write_failed"
    return None


def _report_write_error(
    inspected: LearningOutcome, operation: Operation, error: OSError | ValueError
) -> LearningOutcome:
    reason = _write_failure_reason(error)
    if reason is None:
        return inspected
    return inspected.model_copy(
        update={
            "proposals": tuple(
                p.model_copy(update={"reason": reason})
                if p.proposal_id in operation.proposals and p.disposition == "unsaved"
                else p
                for p in inspected.proposals
            )
        }
    )


async def save_lessons(
    baseline: SourceSnapshot,
    outcome: LearningOutcome,
    result_dir: Path,
    learning_enabled: Callable[[], bool] | None = None,
    observed_losses: frozenset[str] = frozenset(),
) -> LearningOutcome:
    """Save lessons and retire missing revisions against the extraction baseline.

    Even a run with no pending lessons can confirm a missing revision.
    Leave existing dispositions intact; classify unsafe or over-budget proposals
    separately. Convert expected snapshot, policy and I/O failures to proposal
    outcomes. The permission callback is checked at publication, not screening.
    Cancellation propagates after any in-flight worker I/O drains under the lock.
    """
    if outcome.extraction_status != "succeeded" or outcome.permission_issue:
        return finish_pending(
            report_unretired_losses(outcome, observed_losses),
            "unsaved",
            "permissions_unavailable",
        )
    try:
        async with writer_lock(baseline) as fd:
            return await complete_memory_io(
                partial(
                    _publish_prepared,
                    fd,
                    baseline,
                    outcome,
                    result_dir,
                    learning_enabled,
                    observed_losses,
                )
            )
    except LearningDisabled:
        return finish_pending(outcome, "unsaved", "learning_disabled")
    except (OSError, ValueError) as error:
        reason = _save_failure_reason(error)
    return finish_pending(
        report_unretired_losses(outcome, observed_losses), "unsaved", reason
    )


def _save_failure_reason(error: OSError | ValueError) -> str:
    if isinstance(error, CapacityExceeded):
        return "capacity_limit"
    if isinstance(error, UnsafeAppend):
        return "unsafe_markdown_append"
    if isinstance(error, TimeoutError):
        return "lock_timeout"
    if isinstance(error, (SourceUnavailable, FileNotFoundError)):
        return "source_changed"
    return _write_failure_reason(error) or "publication_failed"


def _permission_failure(
    outcome: LearningOutcome, issue: PermissionIssue
) -> LearningOutcome:
    return finish_pending(
        outcome.model_copy(update={"permission_issue": issue}),
        "unsaved",
        "permissions_unavailable",
    )


def _publication_journal(
    baseline: SourceSnapshot, prepared: PreparedPublication
) -> WriteJournal:
    outcome = prepared.outcome
    return WriteJournal(
        identity=outcome.identity,
        baseline_id=baseline.snapshot_id,
        directory=baseline.directory,
        checkout=baseline.checkout,
        operations=prepared.operations,
        incomplete_proposals=tuple(
            p.proposal_id
            for p in outcome.proposals
            if p.disposition == "unsaved" and p.reason == "unsafe_markdown_append"
        ),
        capacity_proposals=tuple(
            p.proposal_id
            for p in outcome.proposals
            if p.disposition == "unsaved" and p.reason == "capacity_limit"
        ),
    )


def _grants(
    prepared: PreparedPublication, proposals: tuple[Proposal, ...]
) -> tuple[Permission, ...]:
    outcome = prepared.outcome
    attempt = digest_payload(
        (outcome.identity.artifact_key, outcome.identity.attempt_id)
    )
    return tuple(
        Permission.issue(
            prepared.results[p.proposal_id],
            attempt,
            p.proposal_id,
            p.topic,
            digest_payload((outcome.baseline_id, p.target.section_id))
            if p.target
            else None,
        )
        for p in proposals
    )


def _publish_prepared(
    fd: int,
    baseline: SourceSnapshot,
    outcome: LearningOutcome,
    result_dir: Path,
    learning_enabled: Callable[[], bool] | None,
    observed_losses: frozenset[str],
) -> LearningOutcome:
    if outcome.baseline_id != baseline.snapshot_id:
        raise SourceChanged("The prepared baseline changed.")
    try:
        session = PermissionSession.open(baseline, learning_enabled)
    except PermissionChanged:
        return _permission_failure(
            report_unretired_losses(outcome, observed_losses), "unavailable"
        )

    publication = None
    try:
        with session.publishing(observed_losses) as matching:
            prepared = prepare_publication(session.snapshot, outcome, matching)
            outcome = prepared.outcome
            if prepared.operations:
                outcome, publication = _begin_publication(session, prepared, result_dir)
            if publication is not None:
                publication.publish(fd, prepared, result_dir)
    except SourceUnavailable:
        if publication is None:
            outcome = finish_pending(outcome, "unsaved", "source_changed")
        else:
            publication.source_changed = True
    except RetirementFailed:
        outcome = finish_pending(outcome, "unsaved", "permissions_unavailable")
    if publication is not None:
        outcome = publication.result()
    return session.report(outcome)


def _begin_publication(
    session: PermissionSession, prepared: PreparedPublication, result_dir: Path
) -> tuple[LearningOutcome, "_Publication | None"]:
    outcome = prepared.outcome
    journal = _publication_journal(session.snapshot, prepared)
    if failure := _write_plan(result_dir, journal):
        return finish_pending(outcome, "unsaved", failure), None
    return outcome, _Publication(session, journal, outcome)


@dataclass
class _Publication:
    """Advance a prepared batch only on confirmed writes under the writer lock."""

    session: PermissionSession
    journal: WriteJournal
    outcome: LearningOutcome
    revoked: set[str] = field(default_factory=set)
    source_changed: bool = False
    interruption: tuple[int, OSError | ValueError] | None = None

    def publish(self, fd: int, prepared: PreparedPublication, result_dir: Path) -> None:
        index = 0
        while index < len(self.journal.operations):
            operation = self.journal.operations[index]
            proposals = tuple(
                p
                for p in self.outcome.proposals
                if p.proposal_id in operation.proposals
            )
            try:
                payload, grants = self.write_operation(
                    fd, prepared, operation, proposals
                )
            except LearningDisabled:
                self.outcome = finish_pending(
                    self.outcome, "unsaved", "learning_disabled"
                )
                break
            except SourceUnavailable:
                raise
            except PermissionChanged:
                self.outcome = _permission_failure(self.outcome, "unavailable")
                break
            except RevocationFailed:
                self.outcome = _permission_failure(self.outcome, "revocation_failed")
                break
            except DecisionChanged:
                if self.drop_file(index, result_dir):
                    continue
                break
            except (OSError, ValueError) as error:
                self.interruption = index, error
                break
            if not self.confirm(index, payload, grants, result_dir):
                break
            index += 1

    def write_operation(
        self,
        fd: int,
        prepared: PreparedPublication,
        operation: Operation,
        proposals: tuple[Proposal, ...],
    ) -> tuple[bytes, tuple[Permission, ...]]:
        grants = _grants(prepared, proposals)
        self.revoke(proposals)
        payload = prepared.payloads[operation.path]
        publish_operation(
            fd,
            self.session.snapshot,
            operation,
            payload,
            partial(self.authorize, proposals),
        )
        return payload, grants

    def result(self) -> LearningOutcome:
        if self.interruption is not None:
            return self.interrupted(*self.interruption)
        outcome = self.with_revocations(self.outcome)
        current = self.session.current
        if self.source_changed:
            outcome = finish_pending(outcome, "unsaved", "source_changed")
        elif (
            not outcome.permission_issue
            and isinstance(current, SourceSnapshot)
            and current.snapshot_id == self.session.snapshot.snapshot_id
        ):
            if not any(p.duplicate_of for p in outcome.proposals):
                return outcome
            return outcome.with_duplicate_locations(current.lesson_matcher)
        observed = tuple(op for op in self.journal.operations if op.observed)
        if not observed:
            return outcome
        journal = self.journal.model_copy(update={"operations": observed})
        try:
            return self.reconcile(outcome, journal)
        except (OSError, ValueError):
            return verify_append_locations(outcome, ())

    def reconcile(
        self, outcome: LearningOutcome, journal: WriteJournal
    ) -> LearningOutcome:
        return reconcile_append(
            outcome, self.session.snapshot.project_root, journal, self.session.current
        )

    def with_revocations(self, outcome: LearningOutcome) -> LearningOutcome:
        # Defer the warning so a rejected file cannot stop independent writes.
        if not self.revoked:
            return outcome
        return outcome.model_copy(
            update={
                "permission_issue": outcome.permission_issue or "interrupted",
                "interrupted_replacements": tuple(sorted(self.revoked)),
            }
        )

    def authorize(self, proposals: tuple[Proposal, ...]) -> None:
        self.session.authorize()
        for proposal in proposals:
            if proposal.target is not None:
                try:
                    verify_evidence(self.session.snapshot, proposal)
                except (ValueError, OSError) as error:
                    raise DecisionChanged("Replacement evidence changed.") from error

    def revoke(self, proposals: tuple[Proposal, ...]) -> None:
        removed = {p.permission_id for p in proposals if p.target and p.permission_id}
        self.session.revoke(removed, partial(self.authorize, proposals))
        self.revoked.update(p.proposal_id for p in proposals if p.target)

    def drop_file(self, index: int, result_dir: Path) -> bool:
        """Discard a rejected fingerprint and check the remaining files from the confirmed prefix."""
        operation = self.journal.operations[index]
        self.outcome = finish_pending(
            self.outcome,
            "unsaved",
            "replacement_proof_or_scope_changed",
            set(operation.proposals),
        )
        if index + 1 == len(self.journal.operations):
            return False
        if not self.replan_remaining(index):
            return False
        if failure := _write_plan(result_dir, self.journal):
            self.outcome = finish_pending(self.outcome, "unsaved", failure)
            return False
        return True

    def replan_remaining(self, index: int) -> bool:
        try:
            matching = self.session.refresh()
            remaining = prepare_publication(
                self.session.snapshot, self.outcome, matching
            )
        except SourceUnavailable:
            raise
        except (OSError, ValueError):
            self.outcome = finish_pending(
                self.outcome, "unsaved", "publication_preparation_failed"
            )
            return False
        self.outcome = remaining.outcome.model_copy(
            update={"writes": self.outcome.writes[:index] + remaining.outcome.writes}
        )
        if not remaining.operations:
            return False
        self.journal = self.journal.model_copy(
            update={
                "operations": self.journal.operations[:index] + remaining.operations
            }
        )
        return True

    def interrupted(self, index: int, error: OSError | ValueError) -> LearningOutcome:
        attempted = self.journal.model_copy(
            update={"operations": self.journal.operations[: index + 1]}
        )
        unattempted = {
            proposal_id
            for op in self.journal.operations[index + 1 :]
            for proposal_id in op.proposals
        }
        # Reconcile last so verified aliases decide which duplicates inherit paths.
        outcome = finish_pending(
            self.outcome, "unsaved", "publication_not_attempted", unattempted
        )
        inspected = self.reconcile(outcome, attempted)
        inspected = _report_write_error(
            inspected, self.journal.operations[index], error
        )
        affected = self.journal.operations[index].proposals
        if not inspected.permission_issue and any(
            p.proposal_id in affected and p.disposition == "saved"
            for p in inspected.proposals
        ):
            inspected = inspected.model_copy(update={"permission_issue": "interrupted"})
        return self.with_revocations(inspected)

    def confirm(
        self,
        index: int,
        payload: bytes,
        grants: tuple[Permission, ...],
        result_dir: Path,
    ) -> bool:
        observed = list(self.journal.operations)
        operation = observed[index]
        snapshot = advance_snapshot(self.session.snapshot, operation, payload)
        if issue := self.session.grant(snapshot, grants):
            self.outcome = self.outcome.model_copy(update={"permission_issue": issue})
        self.revoked.difference_update(operation.proposals)
        observed[index] = operation.model_copy(update={"observed": True})
        self.journal = self.journal.model_copy(update={"operations": tuple(observed)})
        return self.record_confirmation(result_dir, operation)

    def record_confirmation(self, result_dir: Path, operation: Operation) -> bool:
        try:
            write_journal(result_dir, self.journal)
        except (OSError, ValueError):
            self.outcome = finish_pending(
                self.outcome,
                "saved",
                "readback_confirmed_journal_update_failed",
                set(operation.proposals),
            )
            self.outcome = finish_pending(
                self.outcome, "unsaved", "journal_update_failed"
            )
            return False
        self.outcome = finish_pending(
            self.outcome, "saved", "readback_confirmed", set(operation.proposals)
        )
        if self.outcome.permission_issue:
            self.outcome = finish_pending(
                self.outcome, "unsaved", "publication_not_attempted"
            )
            return False
        return True

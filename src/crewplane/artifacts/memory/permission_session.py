"""Manage edit permissions for one publication under the memory writer lock."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial
from typing import Literal, Self

from crewplane.core.memory.learning import LearningOutcome, PermissionIssue

from .permissions import (
    Permission,
    PermissionCapacity,
    PermissionChanged,
    Permissions,
    permission_scope,
)
from .publication_io import (
    LearningDisabled,
    SnapshotMismatch,
    check_enabled,
    check_learning,
    expect_snapshot,
    verified_snapshot,
)
from .publication_locations import PublicationView
from .snapshot import SourceChanged, SourceSnapshot, SourceUnavailable, capture_snapshot


def report_unretired_losses(
    outcome: LearningOutcome, observed_losses: frozenset[str]
) -> LearningOutcome:
    """Report a blocked retirement even when no proposal needs a disposition."""
    if not observed_losses:
        return outcome
    return outcome.model_copy(update={"permission_retirement_failed": True})


class RetirementFailed(ValueError):
    """Observed losses could not be persisted before publication."""


class RevocationFailed(ValueError):
    """A required revocation could not be confirmed."""


class DecisionChanged(ValueError):
    """Current decision evidence no longer supports the prepared replacement."""


type _WriteStatus = Literal["applied", "unchanged", "unknown"]


@dataclass(frozen=True)
class _UnconfirmedWrite:
    """Two possible results of a failed replacement. Neither authorizes edits."""

    before: Permissions
    desired: tuple[Permission, ...]


@dataclass
class PermissionSession:
    """One locked phase. Only an exact observed state can authorize a change."""

    snapshot: SourceSnapshot
    enabled: Callable[[], bool] | None
    _state: Permissions | _UnconfirmedWrite | None
    _baseline_id: str
    current: PublicationView = field(init=False, default="partial")
    retirement_failed: bool = field(init=False, default=False)
    _verification: _WriteStatus = field(init=False, default="unknown")
    _lost: set[str] = field(init=False, default_factory=set)

    @classmethod
    def open(cls, expected: SourceSnapshot, enabled: Callable[[], bool] | None) -> Self:
        snapshot = capture_snapshot(expected.project_root)
        if permission_scope(expected) != permission_scope(snapshot):
            raise SnapshotMismatch(snapshot)
        # Full equality also verifies file identities used for resolving aliases.
        if snapshot == expected:
            snapshot = expected
        check_enabled(enabled)
        try:
            state = Permissions.read(snapshot)
        except (OSError, ValueError) as error:
            raise PermissionChanged("Cannot read current permissions.") from error
        return cls(snapshot, enabled, state, expected.snapshot_id)

    @property
    def state(self) -> Permissions:
        if not isinstance(self._state, Permissions):
            raise PermissionChanged("Permission persistence is unconfirmed.")
        return self._state

    @contextmanager
    def publishing(
        self, observed_losses: frozenset[str] = frozenset()
    ) -> Iterator[dict[str, Permission]]:
        """Prune even on a no-op and finalize every exit before unlocking."""
        self._lost.update(observed_losses)
        try:
            try:
                matching = self._retire_losses(self.snapshot)
            except (LearningDisabled, SourceUnavailable):
                raise
            except (OSError, ValueError) as error:
                self.retirement_failed = True
                raise RetirementFailed("Could not retire missing revisions.") from error
            if self.snapshot.snapshot_id != self._baseline_id:
                raise SourceChanged("The source changed before publication.")
            yield matching
        except SnapshotMismatch as error:
            self._remember_losses(error.current)
            raise
        finally:
            self._finalize()

    def _remember_losses(self, current: SourceSnapshot) -> dict[str, Permission] | None:
        if not isinstance(self._state, Permissions):
            return None
        if permission_scope(current) != permission_scope(self.snapshot):
            return None
        if not self._state.entries:
            return {}
        try:
            matching = self._state.matching(current)
        except (OSError, ValueError):
            # The files can be readable while expanded Markdown exceeds its budget.
            return None
        self._lost.update(self.state.lost_issuance_ids(matching))
        return matching

    def _retire_losses(self, current: SourceSnapshot) -> dict[str, Permission]:
        matching = self._remember_losses(current)
        if matching is None:
            raise SourceUnavailable("Cannot verify the complete lesson inventory.")
        if self._lost:
            self._state = self.state.persist(
                current,
                (p for p in self.state.entries if p.issuance_id not in self._lost),
                partial(check_learning, current, self.enabled),
            )
            matching = {
                key: entry
                for key, entry in matching.items()
                if entry.issuance_id not in self._lost
            }
            self._lost.clear()
        return matching

    def _finalize(self) -> None:
        # Carry lost issuance IDs across a changed guard, even on byte-for-byte
        # restoration. Never replay a failed Markdown or permission write.
        for attempt in range(2):
            try:
                current = capture_snapshot(self.snapshot.project_root)
            except (OSError, ValueError):
                if attempt == 0:
                    continue
                break
            self.current = self.snapshot if current == self.snapshot else current
            if self.retirement_failed or (
                permission_scope(current) != permission_scope(self.snapshot)
            ):
                return
            if isinstance(self._state, _UnconfirmedWrite):
                self._verify_write(self._state, final=True)
            if self._state is None:
                return
            try:
                check_enabled(self.enabled)
                self._retire_losses(self.current)
            except LearningDisabled:
                return
            except SnapshotMismatch as error:
                self._remember_losses(error.current)
                self.current = error.current
                continue
            except SourceUnavailable:
                self.current = "partial"
                continue
            except (OSError, ValueError):
                self.retirement_failed = True
            return
        self.retirement_failed = bool(self._lost) or self.retirement_failed

    def report(self, outcome: LearningOutcome) -> LearningOutcome:
        if outcome.permission_issue == "grant_unconfirmed":
            outcome = outcome.model_copy(
                update={"permission_issue": self._grant_issue()}
            )
        if self.retirement_failed:
            outcome = outcome.model_copy(update={"permission_retirement_failed": True})
        return outcome

    def refresh(self) -> dict[str, Permission]:
        """Replan remaining files against verified identities and current grants."""
        self.snapshot = verified_snapshot(self.snapshot)
        return self.state.matching(self.snapshot)

    def authorize(self) -> None:
        check_enabled(self.enabled)
        self.state.check_current(self.snapshot)

    def revoke(
        self,
        issuance_ids: set[str],
        authorize: Callable[[], None],
    ) -> None:
        if not issuance_ids:
            return
        before = self.state
        keep = tuple(p for p in before.entries if p.issuance_id not in issuance_ids)
        if len(keep) + len(issuance_ids) != len(before.entries):
            raise PermissionChanged("Missing permission for a planned revision.")

        def guard() -> None:
            expect_snapshot(self.snapshot)
            authorize()

        try:
            self._state = before.persist(self.snapshot, keep, guard)
        except (
            LearningDisabled,
            SourceUnavailable,
            DecisionChanged,
            PermissionChanged,
        ):
            raise
        except (OSError, ValueError) as error:
            self._verify_write(_UnconfirmedWrite(before, keep))
            raise RevocationFailed("Permission revocation failed.") from error

    def grant(
        self, snapshot: SourceSnapshot, grants: tuple[Permission, ...]
    ) -> PermissionIssue | None:
        """Only call after readback. A failed grant preserves the confirmed save."""
        self.snapshot = snapshot
        desired = (*self.state.entries, *grants)
        try:
            self._state = self.state.persist(
                snapshot, desired, partial(check_learning, snapshot, self.enabled)
            )
        except PermissionCapacity:
            return "capacity_limit"
        except (OSError, ValueError) as error:
            if isinstance(error, SnapshotMismatch):
                self._remember_losses(error.current)
            self._verify_write(_UnconfirmedWrite(self.state, desired))
            return self._grant_issue()
        return None

    def _grant_issue(self) -> PermissionIssue:
        match self._verification:
            case "applied":
                return "grant_sync_failed"
            case "unchanged":
                return "grant_failed"
            case "unknown":
                return "grant_unconfirmed"

    def _verify_write(self, attempt: _UnconfirmedWrite, final: bool = False) -> None:
        """Only a transient read error allows one more check at finalization."""
        self._state = None
        self._verification = "unknown"
        try:
            current = Permissions.read(self.snapshot)
        except OSError:
            if not final:
                self._state = attempt
            return
        except ValueError:
            return
        if current.unchanged_since(attempt.before):
            self._state = current
            self._verification = "unchanged"
        elif current.entries == attempt.desired:
            self._state = current
            self._verification = "applied"

"""Guard canonical publications against the full post-run source snapshot."""

import errno
import hashlib
import os
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Literal

from crewplane.architecture.safe_file_reads import read_contained_bytes
from crewplane.artifacts.atomic import guarded_write_bytes
from crewplane.core.memory.learning import LearningOutcome, has_standalone_scope
from crewplane.core.memory.markdown import (
    SectionBudgetExceeded,
    markdown_lines,
    reference_bindings,
)
from crewplane.core.memory.project import MEMORY_FILE, MEMORY_ROOT, canonical_markdown
from crewplane.core.memory.section_models import section_contents
from crewplane.core.memory.sections import (
    MarkdownSection,
    SectionBudget,
    section_markdown,
)

from .io import complete_memory_io
from .locking import memory_lock
from .publication_journal import Operation, WriteJournal, write_journal
from .publication_recovery import (
    finish_pending,
    reconcile_append,
)
from .snapshot import (
    SOURCE_LIMIT,
    SourceChanged,
    SourceFile,
    SourceSnapshot,
    capture_snapshot,
    directory_identity,
    memory_directory,
)

_STORAGE_FULL_ERRNOS = {errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)}


class CapacityExceeded(ValueError):
    """A prospective corpus exceeds the source or parsed-section budget."""


class UnsafeAppend(ValueError):
    """A staged lesson append cannot preserve the corpus's Markdown meaning."""


class LearningDisabled(ValueError):
    """Learning permission was withdrawn before canonical publication."""


def _preserves_reference_bindings(
    original: bytes, data: bytes, appended: tuple[str, ...], first_new_line: int
) -> bool:
    if b"[" not in data:
        return True
    expected = list(reference_bindings(original.decode()))
    offset = first_new_line - 1
    for lesson in appended:
        expected.extend(reference_bindings(lesson, offset))
        offset += len(markdown_lines(lesson + "\n\n"))
    return expected == list(reference_bindings(data.decode()))


@asynccontextmanager
async def writer_lock(snapshot: SourceSnapshot) -> AsyncIterator[int]:
    """Hold the persistent writer lock and lend the captured directory descriptor.

    The caller must not close the descriptor or use it outside the context.
    Verify directory identity before acquisition and the directory and lock
    identities after it. Release the lock before closing the directory.
    """
    with memory_directory(snapshot.project_root) as fd:
        if directory_identity(os.fstat(fd)) != snapshot.directory:
            raise SourceChanged("The canonical directory changed.")
        name = ".writer.lock"
        with suppress(FileExistsError):
            os.close(
                os.open(
                    name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=fd,
                )
            )
        path = snapshot.project_root / MEMORY_ROOT / name
        async with memory_lock(path):
            # Do not add a cancellation point while the lock is held before yield.
            _verify_writer_identity(snapshot, fd, path)
            yield fd


def _verify_writer_identity(snapshot: SourceSnapshot, fd: int, lock: Path) -> None:
    with memory_directory(snapshot.project_root) as current:
        identity = directory_identity(os.fstat(current))
        if identity != snapshot.directory or not os.path.samestat(
            os.stat(lock.name, dir_fd=fd, follow_symlinks=False), lock.lstat()
        ):
            raise SourceChanged("The writer directory or lock changed.")


def expect_snapshot(expected: SourceSnapshot) -> None:
    """Recapture the canonical source and raise SourceChanged on a mismatch."""
    if capture_snapshot(expected.project_root).snapshot_id != expected.snapshot_id:
        raise SourceChanged(
            "The checkout or canonical source changed after extraction."
        )


def validate_corpus(
    files: dict[str, bytes],
    parsed: dict[str, tuple[MarkdownSection, ...]],
) -> None:
    """Charge all files against retrieval's corpus budget in file order.

    Trust and charge supplied sections for cached paths without reparsing.
    Populate the caller's cache as uncached files parse successfully, even
    if a later file fails. Translate section-budget failures to CapacityExceeded.
    """
    if sum(map(len, files.values())) > SOURCE_LIMIT:
        raise CapacityExceeded("The canonical corpus would exceed 16 MiB.")
    budget = SectionBudget()
    try:
        for path, data in files.items():
            if path not in parsed:
                parsed[path] = section_markdown(path, data, budget)
                continue
            for section in parsed[path]:
                budget.charge_section(section)
    except SectionBudgetExceeded as error:
        raise CapacityExceeded(str(error)) from error


def publish_operation(
    fd: int,
    snapshot: SourceSnapshot,
    operation: Operation,
    data: bytes,
    learning_enabled: Callable[[], bool] | None = None,
) -> None:
    """Publish and confirm one canonical write without closing the borrowed fd.

    Immediately before the write, recheck the snapshot and destination parent,
    then ask the optional learning permission callback. After closing the owned
    parent descriptor, require a readback with the operation's expected digest.
    """
    if not canonical_markdown(operation.path):
        raise ValueError("Writer destination is outside canonical Markdown.")
    relative = Path(operation.path)
    parent = os.dup(fd)
    try:
        for part in relative.parent.parts:
            child = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent
            )
            os.close(parent)
            parent = child

        def guard() -> None:
            expect_snapshot(snapshot)
            if not os.path.samestat(
                os.fstat(parent),
                (snapshot.project_root / MEMORY_ROOT / relative.parent).lstat(),
            ):
                raise SourceChanged("Destination parent changed during publication.")
            if learning_enabled is not None and not learning_enabled():
                raise LearningDisabled(
                    "Memory learning was disabled before publication."
                )

        guarded_write_bytes(
            parent, relative.name, data, operation.before is not None, guard
        )
    finally:
        os.close(parent)
    _confirm_publication(snapshot, operation)


def _confirm_publication(snapshot: SourceSnapshot, operation: Operation) -> None:
    actual = read_contained_bytes(
        snapshot.project_root, f"{MEMORY_ROOT}/{operation.path}", SOURCE_LIMIT
    )
    if hashlib.sha256(actual).hexdigest() != operation.after:
        raise OSError("Published Markdown could not be confirmed.")


def _append_prefix(original: bytes) -> bytes:
    if not original or original.endswith(b"\n\n"):
        return original
    return original + (b"\n" if original.endswith(b"\n") else b"\n\n")


@dataclass(frozen=True)
class _AppendTarget:
    path: str
    original: SourceFile | None
    before: bytes
    prefix: bytes
    first_new_line: int

    def payload(self, lessons: tuple[str, ...]) -> bytes:
        return self.prefix + ("\n\n".join(lessons) + "\n").encode()

    def original_sections(self) -> tuple[MarkdownSection, ...]:
        return section_markdown(self.path, self.before) if self.original else ()


def _append_target(baseline: SourceSnapshot) -> _AppendTarget:
    original = baseline.root_file
    path = original.path if original else MEMORY_FILE
    before = original.data if original else b""
    prefix = _append_prefix(before)
    return _AppendTarget(path, original, before, prefix, len(prefix.splitlines()) + 1)


def _preserves_sections(
    previous: tuple[MarkdownSection, ...],
    staged: tuple[MarkdownSection, ...],
    lessons: tuple[str, ...],
    first_new_line: int,
) -> bool:
    existing = tuple(section for section in staged if section.line < first_new_line)
    appended = staged[len(existing) :]
    return (
        section_contents(previous) == section_contents(existing)
        and tuple(section.markdown for section in appended) == lessons
        and all(
            section.checks_complete and has_standalone_scope(section)
            for section in appended
        )
    )


@dataclass(frozen=True)
class _AppendScreen:
    target: _AppendTarget
    previous: tuple[MarkdownSection, ...]
    topic_bytes: int
    remaining_budget: SectionBudget

    def rejection(
        self, candidate: str, accepted: Sequence[str], has_references: bool
    ) -> Literal["unsafe_markdown_append", "capacity_limit"] | None:
        target = self.target
        try:
            lesson = candidate.encode()
            sections = section_markdown(target.path, lesson)
            staged = (*accepted, candidate)
            data = target.payload(staged)
            if self.topic_bytes + len(data) > SOURCE_LIMIT:
                return "capacity_limit"
            staged_sections = section_markdown(
                target.path, data, replace(self.remaining_budget)
            )
            if any(not section.checks_complete for section in sections):
                return "unsafe_markdown_append"
            if not _preserves_sections(
                self.previous, staged_sections, staged, target.first_new_line
            ):
                return "unsafe_markdown_append"
            if not has_references or b"[" not in lesson:
                return None
            if not _preserves_reference_bindings(
                target.before, data, staged, target.first_new_line
            ):
                return "unsafe_markdown_append"
        except SectionBudgetExceeded:
            return "capacity_limit"
        except ValueError:
            return "unsafe_markdown_append"
        return None


def _prepare_append_screen(baseline: SourceSnapshot) -> _AppendScreen:
    target = _append_target(baseline)
    previous = target.original_sections()
    topics = {
        file.path: file.data for file in baseline.files if file.path != target.path
    }
    topic_bytes = sum(map(len, topics.values()))
    remaining_budget = SectionBudget()
    try:
        for topic, data in topics.items():
            section_markdown(topic, data, remaining_budget)
    except SectionBudgetExceeded as error:
        raise CapacityExceeded(str(error)) from error
    return _AppendScreen(target, previous, topic_bytes, remaining_budget)


def _reject_incompatible_proposals(
    baseline: SourceSnapshot, outcome: LearningOutcome
) -> LearningOutcome:
    expect_snapshot(baseline)
    screen = _prepare_append_screen(baseline)
    incomplete: set[str] = set()
    over_capacity: set[str] = set()
    accepted: list[str] = []
    has_references = b"[" in screen.target.before
    for proposal in outcome.proposals:
        if proposal.disposition != "pending":
            continue
        rejection = screen.rejection(proposal.markdown, accepted, has_references)
        if rejection == "capacity_limit":
            over_capacity.add(proposal.proposal_id)
        elif rejection == "unsafe_markdown_append":
            incomplete.add(proposal.proposal_id)
        else:
            accepted.append(proposal.markdown)
            has_references |= "[" in proposal.markdown
    if incomplete:
        outcome = finish_pending(
            outcome, "unsaved", "unsafe_markdown_append", incomplete
        )
    if over_capacity:
        outcome = finish_pending(outcome, "unsaved", "capacity_limit", over_capacity)
    return outcome


def _append(
    fd: int,
    baseline: SourceSnapshot,
    outcome: LearningOutcome,
    result_dir: Path,
    learning_enabled: Callable[[], bool] | None,
) -> LearningOutcome:
    target = _append_target(baseline)
    proposals = tuple(p for p in outcome.proposals if p.disposition == "pending")
    lessons = tuple(p.markdown for p in proposals)
    data = target.payload(lessons)
    _validate_append(baseline, target, lessons, data)
    operation = Operation(
        path=target.path,
        before=target.original.sha256 if target.original else None,
        after=hashlib.sha256(data).hexdigest(),
        proposals=tuple(p.proposal_id for p in proposals),
        stage="append",
    )
    journal = _append_journal(baseline, outcome, operation)
    write_journal(result_dir, journal)
    try:
        publish_operation(fd, baseline, operation, data, learning_enabled)
    except (SourceChanged, CapacityExceeded, LearningDisabled):
        raise
    except (OSError, ValueError) as error:
        return _reconcile_publish_error(outcome, baseline.project_root, journal, error)
    return _record_observed_append(result_dir, outcome, journal)


def _validate_append(
    baseline: SourceSnapshot,
    target: _AppendTarget,
    lessons: tuple[str, ...],
    data: bytes,
) -> None:
    parsed: dict[str, tuple[MarkdownSection, ...]] = {}
    try:
        files = {f.path: f.data for f in baseline.files}
        files[target.path] = data
        validate_corpus(files, parsed)
        previous = target.original_sections()
    except CapacityExceeded:
        raise
    except ValueError as error:
        raise UnsafeAppend("The staged Markdown could not be sectioned.") from error
    if not _preserves_sections(
        previous, parsed[target.path], lessons, target.first_new_line
    ) or not _preserves_reference_bindings(
        target.before, data, lessons, target.first_new_line
    ):
        raise UnsafeAppend(
            "The append would change lesson boundaries, scope, or reference bindings, "
            "or leave required checks incomplete."
        )


def _append_journal(
    baseline: SourceSnapshot, outcome: LearningOutcome, operation: Operation
) -> WriteJournal:
    return WriteJournal(
        identity=outcome.identity,
        baseline_id=baseline.snapshot_id,
        directory=baseline.directory,
        checkout=baseline.checkout,
        operations=(operation,),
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


def _reconcile_publish_error(
    outcome: LearningOutcome,
    project_root: Path,
    journal: WriteJournal,
    error: OSError | ValueError,
) -> LearningOutcome:
    inspected = reconcile_append(outcome, project_root, journal)
    proposal_ids = journal.operations[0].proposals
    if isinstance(error, PermissionError) and all(
        p.disposition == "unsaved"
        for p in inspected.proposals
        if p.proposal_id in proposal_ids
    ):
        return finish_pending(outcome, "unsaved", "permission_denied")
    if isinstance(error, OSError) and error.errno in _STORAGE_FULL_ERRNOS:
        return inspected.model_copy(
            update={
                "proposals": tuple(
                    p.model_copy(update={"reason": "storage_full"})
                    if p.proposal_id in proposal_ids and p.disposition == "unsaved"
                    else p
                    for p in inspected.proposals
                )
            }
        )
    return inspected


def _record_observed_append(
    result_dir: Path, outcome: LearningOutcome, journal: WriteJournal
) -> LearningOutcome:
    operation = journal.operations[0]
    observed = journal.model_copy(
        update={"operations": (operation.model_copy(update={"observed": True}),)}
    )
    try:
        write_journal(result_dir, observed)
    except OSError:
        return finish_pending(
            outcome, "saved", "readback_confirmed_journal_update_failed"
        )
    return finish_pending(outcome, "saved", "readback_confirmed")


async def save_lessons(
    baseline: SourceSnapshot,
    outcome: LearningOutcome,
    result_dir: Path,
    learning_enabled: Callable[[], bool] | None = None,
) -> LearningOutcome:
    """Screen, journal and save pending lessons against the extraction baseline.

    Leave existing dispositions intact; classify unsafe or over-budget proposals
    separately. Convert expected snapshot, policy and I/O failures to proposal
    outcomes. The permission callback is checked at publication, not screening.
    Cancellation propagates after any in-flight worker I/O drains under the lock.
    """
    if not any(p.disposition == "pending" for p in outcome.proposals):
        return outcome
    try:
        async with writer_lock(baseline) as fd:
            outcome = await complete_memory_io(
                partial(_reject_incompatible_proposals, baseline, outcome)
            )
            if not any(p.disposition == "pending" for p in outcome.proposals):
                return outcome
            return await complete_memory_io(
                partial(
                    _append,
                    fd,
                    baseline,
                    outcome,
                    result_dir,
                    learning_enabled,
                )
            )
    except LearningDisabled:
        reason = "learning_disabled"
    except CapacityExceeded:
        reason = "capacity_limit"
    except UnsafeAppend:
        reason = "unsafe_markdown_append"
    except TimeoutError:
        reason = "lock_timeout"
    except PermissionError:
        reason = "permission_denied"
    except (OSError, ValueError) as error:
        reason = (
            "storage_full"
            if isinstance(error, OSError) and error.errno in _STORAGE_FULL_ERRNOS
            else "source_changed"
        )
    return finish_pending(outcome, "unsaved", reason)

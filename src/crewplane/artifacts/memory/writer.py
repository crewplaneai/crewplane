"""Guard canonical publications against the full post-run source snapshot."""

import errno
import hashlib
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from functools import partial
from pathlib import Path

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
    SourceSnapshot,
    capture_snapshot,
    directory_identity,
    memory_directory,
)

_STORAGE_FULL_ERRNOS = {errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)}


class CapacityExceeded(ValueError):
    pass


class UnsafeAppend(ValueError):
    pass


class LearningDisabled(ValueError):
    pass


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
            with memory_directory(snapshot.project_root) as current:
                if directory_identity(
                    os.fstat(current)
                ) != snapshot.directory or not os.path.samestat(
                    os.stat(name, dir_fd=fd, follow_symlinks=False), path.lstat()
                ):
                    raise SourceChanged("The writer directory or lock changed.")
            yield fd


def expect_snapshot(expected: SourceSnapshot) -> None:
    if capture_snapshot(expected.project_root).snapshot_id != expected.snapshot_id:
        raise SourceChanged(
            "The checkout or canonical source changed after extraction."
        )


def validate_corpus(
    files: dict[str, bytes],
    parsed: dict[str, tuple[MarkdownSection, ...]],
) -> None:
    """Validate a prospective publication using retrieval's shared corpus budget."""
    if sum(map(len, files.values())) > SOURCE_LIMIT:
        raise CapacityExceeded("The canonical corpus would exceed 16 MiB.")
    budget = SectionBudget()
    try:
        for path, data in files.items():
            if path not in parsed:
                parsed[path] = section_markdown(path, data, budget)
            else:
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
    actual = read_contained_bytes(
        snapshot.project_root, f"{MEMORY_ROOT}/{operation.path}", SOURCE_LIMIT
    )
    if hashlib.sha256(actual).hexdigest() != operation.after:
        raise OSError("Published Markdown could not be confirmed.")


def _append_prefix(original: bytes) -> bytes:
    if not original or original.endswith(b"\n\n"):
        return original
    return original + (b"\n" if original.endswith(b"\n") else b"\n\n")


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


def _reject_incompatible_proposals(
    baseline: SourceSnapshot, outcome: LearningOutcome
) -> LearningOutcome:
    expect_snapshot(baseline)
    original = baseline.root_file
    path = original.path if original else MEMORY_FILE
    before = original.data if original else b""
    prefix = _append_prefix(before)
    first_new_line = len(prefix.splitlines()) + 1
    previous = section_markdown(path, before) if original else ()
    topics = {file.path: file.data for file in baseline.files if file.path != path}
    topic_bytes = sum(map(len, topics.values()))
    remaining_budget = SectionBudget()
    try:
        for topic, data in topics.items():
            section_markdown(topic, data, remaining_budget)
    except SectionBudgetExceeded as error:
        raise CapacityExceeded(str(error)) from error
    incomplete: set[str] = set()
    over_capacity: set[str] = set()
    accepted: list[str] = []
    has_references = b"[" in before
    for proposal in outcome.proposals:
        if proposal.disposition != "pending":
            continue
        try:
            lesson = proposal.markdown.encode()
            sections = section_markdown(path, lesson)
            lesson_has_references = b"[" in lesson
            staged = (*accepted, proposal.markdown)
            data = prefix + ("\n\n".join(staged) + "\n").encode()
            if topic_bytes + len(data) > SOURCE_LIMIT:
                over_capacity.add(proposal.proposal_id)
                continue
            staged_sections = section_markdown(path, data, replace(remaining_budget))
            if (
                any(not section.checks_complete for section in sections)
                or not _preserves_sections(
                    previous, staged_sections, staged, first_new_line
                )
                or (
                    has_references
                    and lesson_has_references
                    and not _preserves_reference_bindings(
                        before, data, staged, first_new_line
                    )
                )
            ):
                incomplete.add(proposal.proposal_id)
                continue
        except SectionBudgetExceeded:
            over_capacity.add(proposal.proposal_id)
            continue
        except ValueError:
            incomplete.add(proposal.proposal_id)
            continue
        accepted.append(proposal.markdown)
        has_references |= lesson_has_references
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
    original = baseline.root_file
    path = original.path if original else MEMORY_FILE
    proposals = tuple(p for p in outcome.proposals if p.disposition == "pending")
    lessons = tuple(p.markdown for p in proposals)
    before = original.data if original else b""
    prefix = _append_prefix(before)
    data = prefix + ("\n\n".join(lessons) + "\n").encode()
    first_new_line = len(prefix.splitlines()) + 1
    parsed: dict[str, tuple[MarkdownSection, ...]] = {}
    try:
        files = {f.path: f.data for f in baseline.files}
        files[path] = data
        validate_corpus(files, parsed)
        previous = section_markdown(path, before) if original else ()
    except CapacityExceeded:
        raise
    except ValueError as error:
        raise UnsafeAppend("The staged Markdown could not be sectioned.") from error
    if not _preserves_sections(
        previous, parsed[path], lessons, first_new_line
    ) or not _preserves_reference_bindings(before, data, lessons, first_new_line):
        raise UnsafeAppend(
            "The append would change lesson boundaries, scope, or reference bindings, "
            "or leave required checks incomplete."
        )
    op = Operation(
        path=path,
        before=original.sha256 if original else None,
        after=hashlib.sha256(data).hexdigest(),
        proposals=tuple(p.proposal_id for p in proposals),
        stage="append",
    )
    journal = WriteJournal(
        identity=outcome.identity,
        baseline_id=baseline.snapshot_id,
        directory=baseline.directory,
        checkout=baseline.checkout,
        operations=(op,),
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
    write_journal(result_dir, journal)
    try:
        publish_operation(fd, baseline, op, data, learning_enabled)
    except (OSError, ValueError) as error:
        if isinstance(error, (SourceChanged, CapacityExceeded, LearningDisabled)):
            raise
        inspected = reconcile_append(outcome, baseline.project_root, journal)
        if isinstance(error, PermissionError) and all(
            p.disposition == "unsaved"
            for p in inspected.proposals
            if p.proposal_id in op.proposals
        ):
            return finish_pending(outcome, "unsaved", "permission_denied")
        if isinstance(error, OSError) and error.errno in _STORAGE_FULL_ERRNOS:
            return inspected.model_copy(
                update={
                    "proposals": tuple(
                        p.model_copy(update={"reason": "storage_full"})
                        if p.proposal_id in op.proposals and p.disposition == "unsaved"
                        else p
                        for p in inspected.proposals
                    )
                }
            )
        return inspected
    observed = journal.model_copy(
        update={"operations": (op.model_copy(update={"observed": True}),)}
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

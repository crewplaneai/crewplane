"""Guard canonical Markdown writes and validate their source snapshots and budgets."""

import hashlib
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from crewplane.architecture.safe_file_reads import read_contained_bytes
from crewplane.artifacts.atomic import guarded_write_bytes
from crewplane.artifacts.atomic_posix import publication_lock_fd
from crewplane.core.memory.markdown import SectionBudgetExceeded
from crewplane.core.memory.project import MEMORY_ROOT, canonical_markdown
from crewplane.core.memory.sections import (
    MarkdownSection,
    SectionBudget,
    section_markdown,
)

from .locking import memory_lock
from .publication_journal import Operation
from .snapshot import (
    SOURCE_LIMIT,
    SourceChanged,
    SourceSnapshot,
    capture_snapshot,
    directory_identity,
    memory_directory,
)


class CapacityExceeded(ValueError):
    """A prospective corpus exceeds the source or parsed-section budget."""


class UnsafeAppend(ValueError):
    """A staged lesson append cannot preserve the corpus's Markdown meaning."""


class LearningDisabled(ValueError):
    """Learning permission was withdrawn before canonical publication."""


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
        async with memory_lock(path) as lock_fd:
            # complete_memory_io copies this context to the publication worker.
            _verify_writer_identity(snapshot, fd, path)
            token = publication_lock_fd.set(lock_fd)
            try:
                yield fd
            finally:
                publication_lock_fd.reset(token)


def _verify_writer_identity(snapshot: SourceSnapshot, fd: int, lock: Path) -> None:
    with memory_directory(snapshot.project_root) as current:
        identity = directory_identity(os.fstat(current))
        if identity != snapshot.directory or not os.path.samestat(
            os.stat(lock.name, dir_fd=fd, follow_symlinks=False), lock.lstat()
        ):
            raise SourceChanged("The writer directory or lock changed.")


def expect_snapshot(expected: SourceSnapshot) -> None:
    verified_snapshot(expected)


class SnapshotMismatch(SourceChanged):
    """Retain a complete observation even if an editor restores the files later."""

    def __init__(self, current: SourceSnapshot) -> None:
        super().__init__("The checkout or canonical source changed after extraction.")
        self.current = current


def verified_snapshot(expected: SourceSnapshot) -> SourceSnapshot:
    """Return the freshly captured canonical source or raise on a mismatch."""
    current = capture_snapshot(expected.project_root)
    if current.snapshot_id != expected.snapshot_id:
        raise SnapshotMismatch(current)
    return current


def check_enabled(enabled: Callable[[], bool] | None) -> None:
    if enabled is not None and not enabled():
        raise LearningDisabled("Project memory was disabled before publication.")


def check_learning(
    snapshot: SourceSnapshot, enabled: Callable[[], bool] | None
) -> None:
    expect_snapshot(snapshot)
    check_enabled(enabled)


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
    check_authority: Callable[[], None] | None = None,
) -> None:
    """Publish and confirm one canonical write without closing the borrowed fd.

    Immediately before the write, recheck the snapshot and destination parent,
    then verify the current authority for the operation. After closing the owned
    parent descriptor, require a readback with the operation's expected digest.
    """
    if not canonical_markdown(operation.path):
        raise ValueError("Writer destination is outside canonical Markdown.")
    relative = Path(operation.path)
    parent = os.dup(fd)
    try:
        for part in relative.parent.parts:
            try:
                child = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent
                )
            except (FileNotFoundError, NotADirectoryError) as error:
                raise SourceChanged(
                    "Destination parent changed during publication."
                ) from error
            os.close(parent)
            parent = child

        def guard() -> None:
            expect_snapshot(snapshot)
            if not os.path.samestat(
                os.fstat(parent),
                (snapshot.project_root / MEMORY_ROOT / relative.parent).lstat(),
            ):
                raise SourceChanged("Destination parent changed during publication.")
            if check_authority is not None:
                check_authority()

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

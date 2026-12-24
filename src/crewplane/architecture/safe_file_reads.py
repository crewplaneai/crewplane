"""Protected, bounded reads shared by artifact consumers."""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from contextlib import AbstractContextManager
from pathlib import Path

from . import safe_file_operations
from .safe_file_paths import is_safe_relative_path

_MAX_READ_CHUNK_BYTES = 1024 * 1024

type FileSignature = tuple[int, int, int, int, int, int]


class FileReadLimitExceeded(ValueError):
    """A protected file exceeds the configured byte limit."""


def open_regular_file(path: Path) -> AbstractContextManager[int]:
    """Return a context manager that owns and closes a protected read descriptor."""
    return safe_file_operations.safe_file_operations().open_regular_file(path)


def open_shared_regular_file(path: Path) -> AbstractContextManager[int]:
    """Allow log appends; callers must revalidate file identity."""
    return safe_file_operations.safe_file_operations().open_shared_regular_file(path)


def stable_file_signature(metadata: os.stat_result) -> FileSignature:
    """Return a signature of file identity, size, timestamps and link count."""
    # Windows stat and fstat expose different legacy ctime semantics.
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_size,
        metadata.st_mtime_ns,
        safe_file_operations.safe_file_operations().signature_timestamp(metadata),
        metadata.st_nlink,
    )


def bounded_file_chunks(descriptor: int) -> Iterator[bytes]:
    """Yield chunks from a caller-owned descriptor positioned at offset zero.

    Leave the descriptor open. Raise ValueError if the byte count differs from
    the initial size.
    """
    remaining = os.fstat(descriptor).st_size
    while chunk := os.read(descriptor, min(_MAX_READ_CHUNK_BYTES, remaining + 1)):
        remaining -= len(chunk)
        if remaining < 0:
            raise ValueError("Source grew while reading protected file bytes.")
        yield chunk
    if remaining:
        raise ValueError("Source was truncated while reading protected file bytes.")


def copy_regular_file(source: Path, destination: Path) -> None:
    """Copy a protected file, closing both descriptors even on failure.

    The destination is created or truncated before copying and is not rolled back
    if the copy fails.
    """
    with (
        open_regular_file(source) as descriptor,
        safe_file_operations.safe_file_operations().open_destination(
            destination
        ) as target,
    ):
        initial = stable_file_signature(os.fstat(descriptor))
        for chunk in bounded_file_chunks(descriptor):
            _write_chunk(target, chunk, destination)
        if _source_changed(initial, descriptor, source):
            raise ValueError(f"Source changed during copy: {source}")


def read_contained_bytes(
    root: Path,
    relative_path: str,
    max_bytes: int | None = None,
    deadline: float | None = None,
) -> bytes:
    """Read a protected file at a safe path relative to root.

    Reject files larger than max_bytes rather than return a prefix. The optional
    absolute time.monotonic() deadline is checked on entry and around each read.
    """
    _check_deadline(deadline)
    if not is_safe_relative_path(relative_path):
        raise ValueError("Contained paths must be safe relative POSIX paths.")
    path = root.joinpath(*relative_path.split("/"))
    with safe_file_operations.safe_file_operations().open_contained_file(
        root, relative_path
    ) as descriptor:
        initial = os.fstat(descriptor)
        limit = (
            initial.st_size if max_bytes is None else min(max_bytes, initial.st_size)
        )
        if initial.st_size > limit:
            raise FileReadLimitExceeded(
                f"File exceeds the {limit}-byte read limit: {path}"
            )
        payload = _read_bounded_payload(descriptor, limit, deadline, path)
        expected = stable_file_signature(initial)
        if len(payload) != initial.st_size or _source_changed(
            expected, descriptor, path
        ):
            raise ValueError(f"File changed during protected read: {path}")
        return bytes(payload)


def _source_changed(expected: FileSignature, descriptor: int, path: Path) -> bool:
    if expected != stable_file_signature(os.fstat(descriptor)):
        return True
    return expected != stable_file_signature(path.lstat())


def _write_chunk(target: int, chunk: bytes, destination: Path) -> None:
    remaining = memoryview(chunk)
    while remaining:
        written = os.write(target, remaining)
        if written == 0:
            raise OSError(f"Copy made no write progress: {destination}")
        remaining = remaining[written:]


def _read_bounded_payload(
    descriptor: int, limit: int, deadline: float | None, path: Path
) -> bytearray:
    payload = bytearray()
    while True:
        _check_deadline(deadline)
        chunk = os.read(
            descriptor, min(_MAX_READ_CHUNK_BYTES, limit - len(payload) + 1)
        )
        _check_deadline(deadline)
        if not chunk:
            return payload
        payload.extend(chunk)
        if len(payload) > limit:
            raise ValueError(f"File grew beyond its read limit: {path}")


def _check_deadline(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("Protected file read deadline expired.")

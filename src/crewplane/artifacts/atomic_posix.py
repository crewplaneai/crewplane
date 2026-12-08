"""POSIX publication by path or relative to a caller-owned directory descriptor.

Path-based publication opens and syncs the parent itself. Guarded publication
keeps using the caller's verified directory and runs its guard after staging the
payload, before publishing the staged file.
"""

from __future__ import annotations

import ctypes
import errno
import os
import stat
import sys
import tempfile
import uuid
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import BinaryIO

_RENAME_EXCL = 0x00000004
_RENAME_NOREPLACE = 1
type _NativeRename = Callable[[int, bytes, int, bytes, int], int]


def publish_bytes(
    path: Path,
    payload: bytes,
    ensure_parent: bool,
    temporary_names: tuple[str, str],
    replace: bool,
) -> Path:
    """Publish bytes atomically and return the supplied path.

    Create missing parents if ``ensure_parent`` is true. Stage in the target's
    parent using the given ``(prefix, suffix)``. Replace the target if ``replace``
    is true; otherwise create it only if absent.
    """
    if ensure_parent:
        path.parent.mkdir(parents=True, exist_ok=True)
    _publish(path, payload, temporary_names, replace)
    return path


def guarded_publish_bytes(
    directory_fd: int,
    name: str,
    payload: bytes,
    replace: bool,
    guard: Callable[[], None],
) -> None:
    """Stage, verify and publish relative to the caller's verified directory."""
    _publish(
        Path(name), payload, ("." + name + ".", ".tmp"), replace, directory_fd, guard
    )


def _publish(
    target: Path,
    payload: bytes,
    names: tuple[str, str],
    replace: bool,
    directory_fd: int | None = None,
    guard: Callable[[], None] | None = None,
) -> None:
    temp: Path | None = None
    stage = "create temporary file"
    try:
        fd, temp = _create_temporary(target, names, directory_fd)
        with os.fdopen(fd, "wb") as stream:
            stage = "write temporary file"
            _write_temporary(stream, payload, target, directory_fd if replace else None)
            stage = "sync temporary file"
            os.fsync(stream.fileno())
        stage = "verify destination"
        if guard is not None:
            guard()
        if replace:
            stage = "replace target"
            _replace_target(temp, target, directory_fd)
            temp = None
        elif directory_fd is None:
            stage = "publish target link"
            os.link(temp, target)
        else:
            stage = "publish absent target"
            _rename_if_absent(directory_fd, temp, target)
            temp = None
        stage = "sync parent directory"
        _sync_parent(target, directory_fd)
    except OSError as error:
        error.add_note(f"Atomic publication failed for '{target}' during {stage}.")
        raise
    finally:
        _discard_temporary(temp, directory_fd)


def _create_temporary(
    target: Path, names: tuple[str, str], directory_fd: int | None
) -> tuple[int, Path]:
    if directory_fd is None:
        fd, path = tempfile.mkstemp(prefix=names[0], suffix=names[1], dir=target.parent)
        return fd, Path(path)

    name = names[0] + uuid.uuid4().hex + names[1]
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory_fd)
    return fd, Path(name)


def _write_temporary(
    stream: BinaryIO, payload: bytes, target: Path, mode_source_fd: int | None
) -> None:
    stream.write(payload)
    stream.flush()
    if mode_source_fd is not None:
        existing = os.stat(target, dir_fd=mode_source_fd, follow_symlinks=False)
        os.fchmod(
            stream.fileno(),
            existing.st_mode & (stat.S_IRWXU | stat.S_IRWXG | stat.S_IRWXO),
        )


def _replace_target(temp: Path, target: Path, directory_fd: int | None) -> None:
    if directory_fd is None:
        temp.replace(target)
    else:
        os.replace(temp, target, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)


def _sync_parent(target: Path, directory_fd: int | None) -> None:
    if directory_fd is None:
        sync_directory(target.parent)
    else:
        _sync(directory_fd)


def _discard_temporary(temp: Path | None, directory_fd: int | None) -> None:
    if temp is None:
        return
    with suppress(OSError):
        if directory_fd is None:
            temp.unlink()
        else:
            os.unlink(temp, dir_fd=directory_fd)


def _rename_if_absent(directory_fd: int, source: Path, target: Path) -> None:
    # A hard-link publication can leave two names for a canonical inode after a crash.
    rename, flag = _no_replace_rename(target)
    if rename(
        directory_fd, os.fsencode(source), directory_fd, os.fsencode(target), flag
    ):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), target)


def _no_replace_rename(target: Path) -> tuple[_NativeRename, int]:
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rename = getattr(libc, "renameatx_np", None)
        flag = _RENAME_EXCL
    else:
        rename = getattr(libc, "renameat2", None)
        flag = _RENAME_NOREPLACE
    if rename is None:
        raise OSError(errno.ENOTSUP, "Atomic no-replace rename is unavailable.", target)
    rename.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    rename.restype = ctypes.c_int
    return rename, flag


def _sync(descriptor: int) -> None:
    try:
        os.fsync(descriptor)
    except OSError as error:
        if not _directory_fsync_is_unsupported(error):
            raise


def sync_directory(path: Path) -> None:
    """Persist directory entry changes on filesystems that support it."""
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError as error:
        if _directory_fsync_is_unsupported(error):
            return
        raise
    try:
        _sync(descriptor)
    finally:
        os.close(descriptor)


def _directory_fsync_is_unsupported(error: OSError) -> bool:
    return error.errno in {
        errno.EINVAL,
        getattr(errno, "ENOTSUP", errno.EINVAL),
        getattr(errno, "EOPNOTSUPP", errno.EINVAL),
    }

from __future__ import annotations

import errno
import os
import selectors
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, mock_open

import pytest

from crewplane.artifacts import atomic_posix
from tests.helpers.processes import kill_process_group


def simulate_rename_failure(
    monkeypatch: pytest.MonkeyPatch,
    device: int,
    failure: int = errno.EINVAL,
    drvfs: bool = True,
) -> None:
    """Simulate a failed Linux renameat2 and the mount containing the destination."""
    native = Mock()
    native.CDLL.return_value.renameat2.return_value = -1
    native.get_errno.return_value = failure
    monkeypatch.setattr(atomic_posix, "ctypes", native)
    monkeypatch.setattr(atomic_posix, "sys", Mock(platform="linux"))
    number = f"{os.major(device)}:{os.minor(device)}" if drvfs else "0:99999"
    mounts = f"1 0 {number} / /mnt/c rw - 9p C: rw,aname=drvfs;path=C:\n"
    monkeypatch.setattr(
        atomic_posix, "open", mock_open(read_data=mounts.encode()), raising=False
    )


@contextmanager
def worker(root: Path, mode: str, title: str):
    process = subprocess.Popen(
        [
            sys.executable,
            "-u",
            "-m",
            "tests.fixtures.memory.store_worker",
            mode,
            str(root),
            title,
        ],
        cwd=Path(__file__).resolve().parents[2],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
        start_new_session=True,
    )
    try:
        yield process
    finally:
        try:
            process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            kill_process_group(process.pid)
            process.communicate(timeout=5)


def line(process: subprocess.Popen[bytes]) -> str:
    assert process.stdout is not None
    result = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while not result.endswith(b"\n"):
            assert selector.select(timeout=5), (
                "memory worker failed to reach its barrier"
            )
            byte = process.stdout.read(1)
            assert byte, "memory worker exited before its barrier"
            result.extend(byte)
    return result.decode().strip()


def release(process: subprocess.Popen[bytes]):
    assert process.stdin is not None
    process.stdin.write(b"continue\n")
    process.stdin.flush()

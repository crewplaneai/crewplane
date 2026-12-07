from __future__ import annotations

import selectors
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

from tests.helpers.processes import kill_process_group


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

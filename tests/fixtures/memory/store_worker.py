"""Exercise first-writer and execution locks in independent processes."""

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from pytest import MonkeyPatch

from crewplane.artifacts import atomic_posix
from crewplane.artifacts.locks import acquire_same_context_lock
from crewplane.artifacts.memory.publication_io import writer_lock
from crewplane.artifacts.memory.snapshot import capture_snapshot
from crewplane.artifacts.memory.writer import save_lessons
from tests.helpers.memory import learning_outcome
from tests.helpers.memory_processes import simulate_rename_failure


def paused_rename(command, **options):
    # Use the worker's pipes for the barrier, preserving the helper's cwd and fds.
    options.pop("stdin")
    options.pop("capture_output")
    script = """
import os, sys
print("paused", flush=True)
if sys.stdin.readline():
    os.rename(*sys.argv[1:])
    print("published", flush=True)
"""
    return subprocess.run([sys.executable, "-c", script, *command[-2:]], **options)


async def main() -> None:
    mode, directory, title = sys.argv[1:]
    root = Path(directory)
    if mode == "execution":
        print("ready", flush=True)
        lock = acquire_same_context_lock(root, **json.loads(title))
        print("locked", flush=True)
        try:
            sys.stdin.readline()
        finally:
            assert lock.release()
    else:
        baseline = capture_snapshot(root)
        results = root / title
        results.mkdir()
        outcome = learning_outcome(baseline, results, title)
        print("ready", flush=True)
        sys.stdin.readline()
        if mode == "rename":
            with (
                MonkeyPatch.context() as monkeypatch,
                patch.object(atomic_posix, "subprocess", run=paused_rename),
            ):
                simulate_rename_failure(monkeypatch, root.stat().st_dev)
                await save_lessons(baseline, outcome, results)
        elif mode == "hold":
            async with writer_lock(baseline):
                print("locked", flush=True)
                sys.stdin.readline()
        else:
            saved = await save_lessons(baseline, outcome, results)
            print(saved.proposals[0].disposition, flush=True)
    print("done", flush=True)


asyncio.run(main())

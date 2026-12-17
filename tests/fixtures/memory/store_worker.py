"""Exercise first-writer and execution locks in independent processes."""

import asyncio
import json
import sys
from pathlib import Path

from crewplane.artifacts.locks import acquire_same_context_lock
from crewplane.artifacts.memory.publication_io import writer_lock
from crewplane.artifacts.memory.snapshot import capture_snapshot
from crewplane.artifacts.memory.writer import save_lessons
from tests.helpers.memory import learning_outcome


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
        if mode == "hold":
            async with writer_lock(baseline):
                print("locked", flush=True)
                sys.stdin.readline()
        else:
            saved = await save_lessons(baseline, outcome, results)
            print(saved.proposals[0].disposition, flush=True)
    print("done", flush=True)


asyncio.run(main())

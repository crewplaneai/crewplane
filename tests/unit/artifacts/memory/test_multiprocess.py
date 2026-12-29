import asyncio
import sys
from pathlib import Path

import pytest

from crewplane.artifacts.memory.locking import memory_lock
from tests.helpers.memory_processes import line, release, worker
from tests.helpers.platforms import requires_lock_recovery

pytestmark = [requires_lock_recovery, pytest.mark.race]


def test_simultaneous_first_writers_preserve_winner_and_record_stale_outcome(
    tmp_path: Path,
):
    directory = tmp_path / ".crewplane/memory"
    directory.mkdir(parents=True)
    (directory / "handbook.md").write_text("- Tracked checkout lesson.\n")
    assert not (directory / ".writer.lock").exists()
    with (
        worker(tmp_path, "append", "first") as first,
        worker(tmp_path, "append", "second") as second,
    ):
        assert line(first) == line(second) == "ready"
        release(first)
        release(second)
        states = [line(first), line(second)]
        assert sorted(states) == ["saved", "unsaved"]
        assert line(first) == line(second) == "done"
    from crewplane.artifacts.memory.permissions import Permissions
    from crewplane.artifacts.memory.snapshot import capture_snapshot

    current = capture_snapshot(tmp_path)
    (winner,) = current.sections_by_path["MEMORY.md"]
    assert Permissions.read(current).matching(current).keys() == {winner.identity}
    content = (directory / "MEMORY.md").read_text()
    assert ("- Keep this complete lesson about first." in content) == (
        states[0] == "saved"
    )
    assert ("- Keep this complete lesson about second." in content) == (
        states[1] == "saved"
    )
    assert (directory / "handbook.md").read_text() == "- Tracked checkout lesson.\n"


def test_crash_releases_persistent_writer_lock_without_replacing_inode(tmp_path):
    directory = tmp_path / ".crewplane/memory"
    directory.mkdir(parents=True)
    with worker(tmp_path, "hold", "held") as process:
        assert line(process) == "ready"
        release(process)
        assert line(process) == "locked"
        inode = (directory / ".writer.lock").stat().st_ino
        process.kill()
        process.wait(timeout=5)
    with worker(tmp_path, "append", "later") as process:
        assert line(process) == "ready"
        release(process)
        assert line(process) == "saved"
    assert (directory / ".writer.lock").stat().st_ino == inode


@pytest.mark.skipif(sys.platform != "linux", reason="Linux descriptor-relative cwd")
def test_rename_holds_writer_lock_after_writer_is_killed(tmp_path: Path) -> None:
    directory = tmp_path / ".crewplane/memory"
    directory.mkdir(parents=True)
    target = directory / "MEMORY.md"

    async def acquire(timeout: float) -> None:
        async with memory_lock(directory / ".writer.lock", timeout_seconds=timeout):
            pass

    with worker(tmp_path, "rename", "first") as process:
        assert line(process) == "ready"
        release(process)
        assert line(process) == "paused"
        process.kill()
        process.wait(timeout=5)
        assert not target.exists()
        try:
            with pytest.raises(TimeoutError):
                asyncio.run(acquire(0))
        finally:
            release(process)
        assert line(process) == "published"
    asyncio.run(acquire(5))
    assert b"- Keep this complete lesson about first." in target.read_bytes()

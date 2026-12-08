import errno
import os
import stat
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from crewplane.artifacts.atomic import guarded_write_bytes
from crewplane.artifacts.memory.snapshot import capture_snapshot
from tests.helpers.platforms import requires_project_memory

pytestmark = requires_project_memory


@pytest.mark.parametrize("replace", [False, True])
def test_publication_guard_observes_flushed_bytes_and_preserves_editor_change(
    tmp_path, replace
):
    target = tmp_path / "MEMORY.md"
    if replace:
        target.write_bytes(b"original")
    fd = os.open(tmp_path, os.O_DIRECTORY)

    def edit():
        staged = next(tmp_path.glob(".MEMORY.md.*.tmp"))
        assert staged.read_bytes() == b"staged"
        target.write_bytes(b"editor")
        raise ValueError("source changed")

    try:
        with pytest.raises(ValueError, match="source changed"):
            guarded_write_bytes(fd, target.name, b"staged", replace, edit)
    finally:
        os.close(fd)
    assert list(tmp_path.iterdir()) == [target]
    assert target.read_bytes() == b"editor"


@pytest.mark.parametrize("mode", [0o640, 0o755])
def test_guarded_replacement_preserves_permission_bits(tmp_path, mode):
    target = tmp_path / "MEMORY.md"
    target.write_bytes(b"original")
    target.chmod(mode)
    original = target.stat()
    fd = os.open(tmp_path, os.O_DIRECTORY)

    def guard():
        assert os.path.samestat(original, target.stat())

    try:
        guarded_write_bytes(fd, target.name, b"updated", True, guard)
    finally:
        os.close(fd)
    assert target.read_bytes() == b"updated"
    assert stat.S_IMODE(target.stat().st_mode) == mode


@pytest.mark.parametrize("expected_errno", [errno.EEXIST, errno.ENOTSUP])
def test_guarded_create_only_failure_preserves_target_and_cleans_up_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, expected_errno: int
) -> None:
    target = tmp_path / "MEMORY.md"
    target.write_bytes(b"original")
    if expected_errno == errno.ENOTSUP:
        monkeypatch.setattr(
            "crewplane.artifacts.atomic_posix.ctypes.CDLL",
            Mock(return_value=object()),
        )
    fd = os.open(tmp_path, os.O_DIRECTORY)

    try:
        with pytest.raises(OSError) as raised:
            guarded_write_bytes(fd, target.name, b"staged", False, lambda: None)
        assert os.path.samestat(os.fstat(fd), tmp_path.stat())
    finally:
        os.close(fd)

    assert raised.value.errno == expected_errno
    assert raised.value.filename == Path(target.name)
    assert raised.value.__notes__ == [
        f"Atomic publication failed for '{target.name}' during publish absent target."
    ]
    assert list(tmp_path.iterdir()) == [target]
    assert target.read_bytes() == b"original"


@pytest.mark.race
def test_interruption_after_first_publication_keeps_canonical_inode_readable(tmp_path):
    root = tmp_path / ".crewplane/memory"
    root.mkdir(parents=True)
    worker = """
import os
import sys
from crewplane.artifacts import atomic_posix
from crewplane.artifacts.atomic import guarded_write_bytes

def interrupted(*args, **kwargs):
    os._exit(99)

# This is the vulnerable interval for link/unlink publication. The directory
# sync is the corresponding first call after an atomic no-replace rename.
os.unlink = interrupted
atomic_posix._sync = interrupted
fd = os.open(sys.argv[1], os.O_DIRECTORY)
guarded_write_bytes(fd, "MEMORY.md", b"## Saved\\n\\nKeep complete content.\\n", False, lambda: None)
"""
    completed = subprocess.run(
        [sys.executable, "-c", worker, str(root)], timeout=10, check=False
    )
    assert completed.returncode == 99
    target = root / "MEMORY.md"
    assert target.stat().st_nlink == 1
    assert list(root.iterdir()) == [target]
    assert capture_snapshot(tmp_path).files[0].data == target.read_bytes()

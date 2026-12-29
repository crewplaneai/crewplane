import errno
import os
import stat
import subprocess
import sys
from collections.abc import Iterator
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock

import pytest

from crewplane.artifacts.atomic import guarded_write_bytes
from crewplane.artifacts.memory.snapshot import capture_snapshot
from crewplane.cli.memory.setup_project import initialize_directory
from crewplane.core.memory.project import project_memory_enabled
from tests.helpers.memory_processes import simulate_rename_failure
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


@pytest.fixture
def directory_fd(tmp_path: Path) -> Iterator[int]:
    fd = os.open(tmp_path, os.O_DIRECTORY)
    try:
        yield fd
    finally:
        os.close(fd)


def _emulate_ren(
    command: list[str], cwd: str, **options: object
) -> subprocess.CompletedProcess[str]:
    assert command[:-2] == [
        "/mnt/c/Windows/System32/cmd.exe",
        "/d",
        "/v:off",
        "/c",
        "ren",
    ]
    assert options["timeout"]
    source, target = command[-2:]
    fd = int(Path(cwd).name)
    try:
        os.stat(target, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        os.rename(source, target, src_dir_fd=fd, dst_dir_fd=fd)
        return subprocess.CompletedProcess(command, 0)
    return subprocess.CompletedProcess(command, 1)


def _reject_no_replace_flag(
    monkeypatch: pytest.MonkeyPatch, failure: int, directory_fd: int, drvfs: bool = True
) -> Mock:
    simulate_rename_failure(monkeypatch, os.fstat(directory_fd).st_dev, failure, drvfs)
    run = Mock(side_effect=_emulate_ren)
    monkeypatch.setattr(subprocess, "run", run)
    return run


@pytest.mark.parametrize("failure", [errno.EINVAL, errno.EOPNOTSUPP])
def test_guarded_create_on_filesystem_without_no_replace_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, directory_fd: int, failure: int
) -> None:
    _reject_no_replace_flag(monkeypatch, failure, directory_fd)

    target = initialize_directory(tmp_path)
    assert target.read_bytes() == b"# Project memory\n"
    assert target.stat().st_nlink == 1
    assert list(target.parent.iterdir()) == [target]
    target.write_bytes(b"authored")
    assert initialize_directory(tmp_path).read_bytes() == b"authored"


@pytest.mark.parametrize(
    "failure", [FileNotFoundError(), subprocess.TimeoutExpired("ren", 10)]
)
def test_failed_fresh_setup_does_not_enable_memory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    directory_fd: int,
    failure: Exception,
) -> None:
    run = _reject_no_replace_flag(monkeypatch, errno.EINVAL, directory_fd)
    run.side_effect = failure

    with pytest.raises(OSError):
        initialize_directory(tmp_path)
    assert not project_memory_enabled(tmp_path)


@pytest.mark.race
@pytest.mark.parametrize("existing", ["empty", "populated", "swapped"])
def test_failed_setup_keeps_existing_or_concurrent_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, directory_fd: int, existing: str
) -> None:
    memory = tmp_path / ".crewplane/memory"
    if existing == "empty":
        memory.mkdir(parents=True)

    def fail(command: list[str], **options: object) -> None:
        assert command[-1] == "MEMORY.md" and options["cwd"]
        if existing == "populated":
            (memory / "notes.md").write_bytes(b"editor")
        if existing == "swapped":
            memory.rename(memory.with_name("old"))
            memory.mkdir()
        raise PermissionError

    run = _reject_no_replace_flag(monkeypatch, errno.EINVAL, directory_fd)
    run.side_effect = fail
    with pytest.raises(PermissionError):
        initialize_directory(tmp_path)
    assert memory.is_dir()
    if existing == "populated":
        assert (memory / "notes.md").read_bytes() == b"editor"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux descriptor-relative cwd")
@pytest.mark.parametrize("descriptor", [0, 1, 2])
def test_drvfs_rename_with_directory_in_standard_stream_slot(
    tmp_path: Path, descriptor: int
) -> None:
    program = """
import os, subprocess, sys
from pytest import MonkeyPatch
from crewplane.artifacts.atomic import guarded_write_bytes
from tests.helpers.memory_processes import simulate_rename_failure

run = subprocess.run
def rename(command, **options):
    script = "import os, sys; os.rename(*sys.argv[1:])"
    return run([sys.executable, "-c", script, *command[-2:]], **options)

fd = int(sys.argv[2])
os.close(fd)
assert os.open(sys.argv[1], os.O_DIRECTORY) == fd
with MonkeyPatch.context() as patch:
    simulate_rename_failure(patch, os.fstat(fd).st_dev)
    patch.setattr(subprocess, "run", rename)
    guarded_write_bytes(fd, "target", b"complete", False, lambda: None)
"""
    subprocess.run(
        [sys.executable, "-c", program, str(tmp_path), str(descriptor)],
        timeout=15,
        check=True,
    )
    assert (tmp_path / "target").read_bytes() == b"complete"


@pytest.mark.parametrize(
    ("name", "drvfs", "expected_errno"),
    [
        ("MEMORY.md", False, errno.EINVAL),
        ("notes&more.md", True, errno.ENOTSUP),
        ("MEMORY.md", True, errno.ETIMEDOUT),
    ],
)
def test_unavailable_or_unsafe_fallback_leaves_no_destination(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    directory_fd: int,
    name: str,
    drvfs: bool,
    expected_errno: int,
) -> None:
    run = _reject_no_replace_flag(monkeypatch, errno.EINVAL, directory_fd, drvfs)
    run.side_effect = subprocess.TimeoutExpired("ren", 10)
    with pytest.raises(OSError) as raised:
        guarded_write_bytes(directory_fd, name, b"staged", False, Mock())

    assert raised.value.errno == expected_errno
    assert not list(tmp_path.iterdir())


@pytest.mark.race
@pytest.mark.parametrize("failure", [errno.EINVAL, errno.EACCES])
def test_failed_no_replace_rename_never_overwrites_a_competing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, directory_fd: int, failure: int
) -> None:
    target = tmp_path / "permissions.json"
    _reject_no_replace_flag(monkeypatch, failure, directory_fd)

    def competing_write() -> None:
        target.write_bytes(b"editor")

    with pytest.raises(OSError) as raised:
        guarded_write_bytes(
            directory_fd, target.name, b"staged", False, competing_write
        )

    assert raised.value.errno == (errno.EEXIST if failure == errno.EINVAL else failure)
    assert target.read_bytes() == b"editor"
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.race
@pytest.mark.parametrize("interrupt", [True, False])
def test_fallback_publishes_complete_bytes_before_any_editor_can_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, directory_fd: int, interrupt: bool
) -> None:
    target = tmp_path / "permissions.json"
    payload = b'{"checkout":["/project"],"directory":[1,2],"permissions":[]}'
    run = _reject_no_replace_flag(monkeypatch, errno.EINVAL, directory_fd)
    open_file = os.open

    def first_visibility() -> None:
        if interrupt:
            raise InterruptedError
        target.write_bytes(b"editor")

    def open_exclusive(name, flags, mode=0o777, dir_fd=None):
        fd = open_file(name, flags, mode, dir_fd=dir_fd)
        if flags & os.O_CREAT and Path(name).name == target.name:
            if interrupt:
                os.close(fd)
            first_visibility()
        return fd

    def publish(*args, **kwargs):
        result = _emulate_ren(*args, **kwargs)
        first_visibility()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", open_exclusive)
        run.side_effect = publish
        with pytest.raises(InterruptedError) if interrupt else nullcontext():
            guarded_write_bytes(directory_fd, target.name, payload, False, Mock())

    assert target.read_bytes() == (payload if interrupt else b"editor")
    assert target.stat().st_nlink == 1
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.race
def test_failed_fallback_preserves_replacement_immediately_before_unlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, directory_fd: int
) -> None:
    target = tmp_path / "permissions.json"
    replacement = tmp_path / "editor"
    replacement.write_bytes(b"edited")
    run = _reject_no_replace_flag(monkeypatch, errno.EINVAL, directory_fd)
    run.side_effect = None
    run.return_value = subprocess.CompletedProcess("ren", 1)
    unlink = os.unlink

    def replace_before_cleanup(name, dir_fd):
        if run.called or target.exists():
            replacement.replace(target)
        unlink(name, dir_fd=dir_fd)

    with monkeypatch.context() as patch, pytest.raises(OSError) as raised:
        patch.setattr(os, "write", Mock(return_value=0))
        patch.setattr(os, "unlink", replace_before_cleanup)
        guarded_write_bytes(directory_fd, target.name, b"staged", False, Mock())
    assert raised.value.errno == errno.EIO

    assert target.read_bytes() == b"edited"
    assert list(tmp_path.iterdir()) == [target]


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
    assert target.read_bytes() == b"## Saved\n\nKeep complete content.\n"
    assert capture_snapshot(tmp_path).files[0].data == target.read_bytes()

import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from crewplane.cli.memory.setup_project import initialize_directory
from crewplane.core.memory.project import (
    MEMORY_FILE,
    MEMORY_ROOT,
    project_memory_enabled,
)
from tests.helpers.platforms import requires_project_memory

pytestmark = requires_project_memory


@pytest.mark.parametrize("kind", ["file", "symlink", "directory"])
def test_conflicting_or_authored_entry_is_never_replaced(tmp_path, kind):
    parent = tmp_path / MEMORY_ROOT
    parent.mkdir(parents=True)
    target = parent / MEMORY_FILE
    if kind == "file":
        target.write_bytes(b"Hand-authored\r\n")
        assert initialize_directory(tmp_path) == target
        assert target.read_bytes() == b"Hand-authored\r\n"
    else:
        target.symlink_to(tmp_path) if kind == "symlink" else target.mkdir()
        with pytest.raises((OSError, ValueError)):
            initialize_directory(tmp_path)
        assert target.exists()


def test_initialized_read_only_memory_needs_no_new_file(tmp_path):
    target = initialize_directory(tmp_path)
    target.write_bytes(b"Hand-authored\r\n")
    target.parent.chmod(0o555)
    try:
        if os.access(target.parent, os.W_OK):
            pytest.skip("Process can write read-only directories")
        assert initialize_directory(tmp_path) == target
        assert target.read_bytes() == b"Hand-authored\r\n"
    finally:
        target.parent.chmod(0o700)


@pytest.mark.race
def test_concurrent_setup_publishes_one_file(tmp_path):
    ready = Barrier(2)

    def initialize(worker):
        assert worker in (0, 1)
        ready.wait(timeout=5)
        return initialize_directory(tmp_path).stat().st_ino

    with ThreadPoolExecutor(2) as pool:
        a, b = pool.map(initialize, range(2))
    assert a == b and project_memory_enabled(tmp_path)

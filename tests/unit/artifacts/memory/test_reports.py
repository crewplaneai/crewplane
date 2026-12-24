import os
from types import SimpleNamespace

import pytest

from crewplane.artifacts.memory import reports
from crewplane.artifacts.naming import run_summary_relative_path
from tests.helpers.platforms import requires_posix, symlink_or_skip


@pytest.mark.parametrize(
    "relative", [run_summary_relative_path(), "adapter/summary.md"]
)
def test_missing_summary_in_existing_directory_requires_execution(tmp_path, relative):
    summary = tmp_path / relative
    summary.parent.mkdir()

    with pytest.raises(FileNotFoundError):
        reports.merge_summary(summary, learning="", stages=tmp_path)

    assert not summary.exists()
    assert reports.merge_summary(summary, execution="run\n", stages=tmp_path) == summary
    assert summary.read_bytes() == b"run\n"


def test_only_default_execution_summary_can_create_its_directory(tmp_path):
    default = tmp_path / run_summary_relative_path()
    custom = tmp_path / "adapter" / "summary.md"

    with pytest.raises(ValueError, match="original summary directory"):
        reports.merge_summary(default, learning="", stages=tmp_path)
    with pytest.raises(ValueError, match="original summary directory"):
        reports.merge_summary(custom, execution="run\n", stages=tmp_path)
    assert not default.parent.exists()
    assert not custom.parent.exists()

    assert reports.merge_summary(default, execution="run\n", stages=tmp_path) == default
    assert default.read_bytes() == b"run\n"


def test_default_execution_summary_rejects_a_linked_directory(tmp_path):
    stages = tmp_path / "run"
    stages.mkdir()
    summary = stages / run_summary_relative_path()
    target = tmp_path / "other"
    target.mkdir()
    if os.name == "nt":
        from tests.helpers.windows_junctions import set_junction

        summary.parent.mkdir()
        set_junction(summary.parent, target)
    else:
        symlink_or_skip(summary.parent, target, target_is_directory=True)

    with pytest.raises(ValueError):
        reports.merge_summary(summary, execution="run\n", stages=stages)

    assert not list(target.iterdir())


@requires_posix
def test_summary_lock_times_out_under_contention_without_publishing(
    tmp_path, monkeypatch
):
    fcntl = pytest.importorskip("fcntl")

    summary = tmp_path / "summary.md"
    summary.write_bytes(b"original\n")
    clock = iter((0.0, 0.0, 10.0))
    polls = []
    with (
        (tmp_path / ".summary.lock").open("wb") as holder,
        monkeypatch.context() as patch,
    ):
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        patch.setattr(
            reports,
            "time",
            SimpleNamespace(monotonic=clock.__next__, sleep=polls.append),
        )

        with pytest.raises(TimeoutError, match="Timed out publishing the run summary"):
            reports.merge_summary(summary, execution="replacement\n")

        assert summary.read_bytes() == b"original\n"

    assert polls == [0.025]
    assert reports.merge_summary(summary, execution="replacement\n") == summary
    assert summary.read_bytes() == b"replacement\n"


@requires_posix
def test_summary_lock_spans_publication_and_releases_after_write_failure(
    tmp_path, monkeypatch
):
    fcntl = pytest.importorskip("fcntl")

    summary = tmp_path / "summary.md"
    summary.write_bytes(b"original\n")
    lock_path = tmp_path / ".summary.lock"

    def check_lock_and_fail(path, payload, ensure_parent):
        assert path == summary
        assert payload == b"replacement\n"
        assert not ensure_parent
        with lock_path.open("rb") as competing, pytest.raises(BlockingIOError):
            fcntl.flock(competing, fcntl.LOCK_EX | fcntl.LOCK_NB)
        raise OSError("Publication failed")

    with monkeypatch.context() as patch:
        patch.setattr(reports, "atomic_write_bytes", check_lock_and_fail)
        with pytest.raises(OSError, match="Publication failed"):
            reports.merge_summary(summary, execution="replacement\n")

    assert summary.read_bytes() == b"original\n"
    with lock_path.open("rb") as competing:
        fcntl.flock(competing, fcntl.LOCK_EX | fcntl.LOCK_NB)

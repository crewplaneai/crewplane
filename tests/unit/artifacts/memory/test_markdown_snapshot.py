import errno
import os
from contextlib import nullcontext
from unittest.mock import Mock

import pytest

from crewplane.artifacts.memory import snapshot
from crewplane.artifacts.memory.index import prepare_memory
from crewplane.cli.memory.setup_project import initialize_directory
from crewplane.core.memory.project import MEMORY_ROOT, project_memory_enabled
from tests.helpers.platforms import requires_project_memory

pytestmark = requires_project_memory


@pytest.mark.race
@pytest.mark.parametrize("writable", [False, True])
def test_preparation_uses_root_spelling_captured_before_an_edit(tmp_path, writable):
    from crewplane.core.memory.lexical import lexically_relevant
    from crewplane.core.memory.query import QueryContribution, build_query

    memory = tmp_path / ".crewplane/memory"
    memory.mkdir(parents=True)
    root = memory / "memory.md"
    root.write_bytes(b"# Project memory\n\n- For retries, use a queue token.\n")
    if not (memory / "MEMORY.md").exists():
        pytest.skip("The test volume uses case-sensitive names.")
    captured = snapshot.capture_snapshot(tmp_path)
    root.write_bytes(b"# Project memory\n\nAn intervening edit.\n")

    prepared = prepare_memory(captured, writable)

    assert prepared.root_path == "memory.md"
    (lesson,) = prepared.sections
    assert "use a queue token." in lesson.content
    for text, eligible in [("Reduce MEMORY.md usage", False), ("queue token", True)]:
        query = build_query(
            (QueryContribution(kind="literal", source="test", text=text),)
        )
        assert lexically_relevant(lesson, query, False) == eligible


def test_complete_inventory_ignores_navigation_reports_and_generated_state(tmp_path):
    path = initialize_directory(tmp_path)
    directory = path.parent
    (directory / "topics").mkdir()
    topic = directory / "topics/sql.md"
    topic.write_bytes(b"- Schema: Foreign keys require a transaction.\r\n")
    for name in ("summary.md", ".pending.md", "op.tmp.md", "backup.md", "store.json"):
        (directory / name).write_bytes(b"ignored")
    before = snapshot.capture_snapshot(tmp_path)
    assert [f.path for f in before.files] == ["MEMORY.md", "topics/sql.md"]
    assert before.files[1].data == topic.read_bytes()
    assert snapshot.capture_snapshot(tmp_path) == before
    topic.rename(topic.with_name("renamed.md"))
    assert snapshot.capture_snapshot(tmp_path).snapshot_id != before.snapshot_id
    path.unlink()
    topic.with_name("renamed.md").unlink()
    assert snapshot.capture_snapshot(tmp_path).files == ()


@pytest.mark.parametrize("unsafe", ["symlink", "invalid_utf8", "aggregate", "root"])
def test_capture_never_returns_partial_or_stale_content(tmp_path, monkeypatch, unsafe):
    path = initialize_directory(tmp_path)
    outside = tmp_path / "outside.md"
    outside.write_bytes(b"external")
    if unsafe == "root":
        path.unlink()
        path.parent.rmdir()
        path.parent.symlink_to(tmp_path, target_is_directory=True)
    elif unsafe == "symlink":
        (path.parent / "lesson.md").symlink_to(outside)
    elif unsafe == "invalid_utf8":
        path.write_bytes(b"\xff")
    else:
        monkeypatch.setattr(snapshot, "SOURCE_LIMIT", 3)
    with pytest.raises(snapshot.SourceUnavailable):
        snapshot.capture_snapshot(tmp_path)
    assert outside.read_bytes() == b"external"


def test_protected_case_aliases_share_the_source_byte_budget(tmp_path, monkeypatch):
    root = initialize_directory(tmp_path).parent
    data = b"- Queues: Inspect the active lease.\n"
    topic = root / "Queues.md"
    topic.write_bytes(data)
    if not (root / "queues.md").exists():
        pytest.skip("The test volume uses case-sensitive names.")
    captured = snapshot.capture_snapshot(tmp_path)
    monkeypatch.setattr(snapshot, "SOURCE_LIMIT", len(data))

    files = snapshot.read_source_files(
        tmp_path,
        captured.checkout,
        captured.directory,
        ("queues.md", "Queues.md"),
    )

    assert files["queues.md"] == files["Queues.md"]
    assert files["Queues.md"].path == "Queues.md"
    assert files["Queues.md"].data == data


@pytest.mark.race
def test_partial_reads_charge_only_confirmed_new_files(tmp_path, monkeypatch):
    memory = initialize_directory(tmp_path).parent
    for name in ("changing.md", "kept.md", "next.md"):
        (memory / name).write_bytes(b"four")
    captured = snapshot.capture_snapshot(tmp_path)
    read = snapshot.read_contained_bytes
    reads = []

    def edit_after_read(project, path, budget):
        data = read(project, path, budget)
        reads.append((path, budget))
        if path == f"{MEMORY_ROOT}/changing.md":
            (memory / "changing.md").write_bytes(b"changed during inspection")
        return data

    monkeypatch.setattr(snapshot, "read_contained_bytes", edit_after_read)
    monkeypatch.setattr(snapshot, "SOURCE_LIMIT", 8)

    files = snapshot.read_source_files(
        tmp_path,
        captured.checkout,
        captured.directory,
        ("missing.md", "summary.md", "changing.md", "kept.md", "kept.md", "next.md"),
    )

    expected = {file.path: file for file in captured.files}
    assert list(files.items()) == [
        ("missing.md", None),
        ("kept.md", expected["kept.md"]),
        ("next.md", expected["next.md"]),
    ]
    assert reads == [
        (f"{MEMORY_ROOT}/changing.md", 8),
        (f"{MEMORY_ROOT}/kept.md", 8),
        (f"{MEMORY_ROOT}/next.md", 4),
    ]


def test_checkout_identity_distinguishes_non_git_unborn_branch_and_detached(
    tmp_path, isolated_git
):
    project = tmp_path / "project"
    project.mkdir()
    original_identity = snapshot.checkout_identity(project)
    (tmp_path / ".git").mkdir()
    assert snapshot.checkout_identity(project) == original_identity

    marker = project / ".git"
    marker.write_bytes(b"gitdir: missing\n")
    with pytest.raises(snapshot.SourceUnavailable, match="Git checkout identity"):
        snapshot.checkout_identity(project)
    marker.unlink()

    isolated_git.run_text(tmp_path, "init", "--initial-branch=memory")
    git_dir = isolated_git.run_text(tmp_path, "rev-parse", "--absolute-git-dir")
    assert snapshot.checkout_identity(project) == (
        git_dir,
        "refs/heads/memory",
        "unborn",
    )

    isolated_git.run_text(tmp_path, "commit", "--allow-empty", "-m", "Baseline")
    commit = isolated_git.run_text(tmp_path, "rev-parse", "HEAD")
    assert snapshot.checkout_identity(project) == (git_dir, "refs/heads/memory", commit)
    isolated_git.run_text(tmp_path, "checkout", "--detach")
    assert snapshot.checkout_identity(project) == (git_dir, "detached", commit)


def test_expired_capture_deadline_does_not_start_capture(tmp_path, monkeypatch):
    def unexpected_capture(*args):
        pytest.fail(f"Capture started after its deadline: {args!r}")

    monkeypatch.setattr(snapshot, "checkout_identity", unexpected_capture)

    with pytest.raises(TimeoutError, match="Whole memory compilation deadline"):
        snapshot.capture_snapshot(tmp_path, deadline=float("-inf"))


def test_failed_inventory_closes_its_walk_with_the_traceback_retained(
    tmp_path, monkeypatch
):
    path = initialize_directory(tmp_path)
    timeout = TimeoutError("inventory deadline")
    walk_fds = []

    def expire_after_directory(items, deadline):
        assert deadline == float("inf")
        _, _, _, walking_fd = next(iter(items))
        walk_fds.append(walking_fd)
        raise timeout

    monkeypatch.setattr(snapshot, "within_compilation_deadline", expire_after_directory)

    with snapshot.memory_directory(tmp_path) as caller_fd:
        monkeypatch.setattr(
            snapshot, "memory_directory", Mock(return_value=nullcontext(caller_fd))
        )
        with pytest.raises(TimeoutError) as failure:
            snapshot.capture_snapshot(tmp_path, deadline=float("inf"))
        assert failure.value is timeout
        assert os.fstat(caller_fd).st_ino == path.parent.stat().st_ino
        (walking_fd,) = walk_fds
        with pytest.raises(OSError) as closed:
            os.fstat(walking_fd)
        assert closed.value.errno == errno.EBADF


def test_prepare_writable_and_read_only_track_current_markdown(tmp_path):
    path = initialize_directory(tmp_path)
    path.write_bytes(b"# Project memory\n\n- Linux only. Use 3 attempts.\n")
    view = prepare_memory(snapshot.capture_snapshot(tmp_path), True)
    assert view.sections[-1].scope == ""
    assert "Linux only." in view.sections[-1].content
    assert prepare_memory(snapshot.capture_snapshot(tmp_path), False) == view
    index = tmp_path / ".crewplane/cache/memory-index.sqlite3"
    before = index.read_bytes()
    path.write_bytes(b"# Project memory\n\n- Use 5 attempts.\n")
    current = prepare_memory(snapshot.capture_snapshot(tmp_path), False)
    assert current.sections[0].content.endswith("Use 5 attempts.")
    assert current.snapshot_id != view.snapshot_id
    assert index.read_bytes() == before
    assert sorted(f.name for f in index.parent.iterdir()) == [index.name]


def test_absent_and_empty_sources_are_distinct(tmp_path):
    assert not project_memory_enabled(tmp_path)
    with pytest.raises(snapshot.SourceUnavailable):
        snapshot.capture_snapshot(tmp_path)
    directory = tmp_path / MEMORY_ROOT
    directory.mkdir(parents=True)
    assert project_memory_enabled(tmp_path)
    assert not snapshot.capture_snapshot(tmp_path).files


def test_markdown_symlink_to_directory_invalidates_the_entire_capture(tmp_path):
    path = initialize_directory(tmp_path)
    path.with_name("valid.md").write_bytes(b"- Restart the queue.\n")
    path.unlink()
    path.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(snapshot.SourceUnavailable, match="MEMORY.md"):
        snapshot.capture_snapshot(tmp_path)


@pytest.mark.race
@pytest.mark.parametrize("changes", [1, 3])
def test_unstable_read_retries_only_complete_captures(tmp_path, monkeypatch, changes):
    path = initialize_directory(tmp_path)
    read = snapshot.read_contained_bytes
    calls = 0

    def edit_after_read(*args):
        nonlocal calls
        data = read(*args)
        calls += 1
        if calls <= changes:
            path.write_bytes(data + b"editor change\n")
        return data

    monkeypatch.setattr(snapshot, "read_contained_bytes", edit_after_read)
    if changes == 3:
        with pytest.raises(snapshot.SourceChanged):
            snapshot.capture_snapshot(tmp_path)
        assert calls == 3
    else:
        assert snapshot.capture_snapshot(tmp_path).files[0].data == path.read_bytes()
        assert calls == 2

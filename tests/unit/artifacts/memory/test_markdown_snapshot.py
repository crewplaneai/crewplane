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
    root.write_bytes(b"# Project memory\n\n## Retry\n\nUse a queue token.\n")
    if not (memory / "MEMORY.md").exists():
        pytest.skip("The test volume uses case-sensitive names.")
    captured = snapshot.capture_snapshot(tmp_path)
    root.write_bytes(b"# Project memory\n\nAn intervening edit.\n")

    prepared = prepare_memory(captured, writable)

    assert prepared.root_path == "memory.md"
    (lesson,) = prepared.sections
    assert "Use a queue token." in lesson.content
    for text, eligible in [("Reduce MEMORY.md usage", False), ("queue token", True)]:
        query = build_query(
            (QueryContribution(kind="literal", source="test", text=text),)
        )
        assert lexically_relevant(lesson, query, False, prepared.root_path) == eligible


def test_complete_inventory_ignores_navigation_reports_and_generated_state(tmp_path):
    path = initialize_directory(tmp_path)
    directory = path.parent
    (directory / "topics").mkdir()
    topic = directory / "topics/sql.md"
    topic.write_bytes(b"## Schema\r\nForeign keys require a transaction.\r\n")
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
    data = b"## Queues\n\nInspect the active lease.\n"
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


def test_prepare_writable_and_read_only_track_current_markdown(tmp_path):
    path = initialize_directory(tmp_path)
    path.write_bytes(b"# Notes\n\nLinux only.\n\n## Retry\n\nUse 3 attempts.\n")
    view = prepare_memory(snapshot.capture_snapshot(tmp_path), True)
    assert view.sections[-1].scope == "# Notes\n\nLinux only."
    assert prepare_memory(snapshot.capture_snapshot(tmp_path), False) == view
    index = tmp_path / ".crewplane/cache/memory-index.sqlite3"
    before = index.read_bytes()
    path.write_bytes(b"# Notes\n\nUse 5 attempts.\n")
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
    path.with_name("valid.md").write_bytes(b"## Restart\n\nRestart the queue.\n")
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

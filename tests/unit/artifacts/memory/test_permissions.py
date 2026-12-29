"""Real filesystem boundaries for local permission state."""

import json
import os
from dataclasses import replace
from unittest.mock import Mock

import pytest

from crewplane.artifacts.memory import permissions
from crewplane.artifacts.memory.permissions import (
    Permission,
    PermissionCapacity,
    Permissions,
)
from crewplane.artifacts.memory.snapshot import capture_snapshot
from crewplane.core.memory.models import digest_payload
from tests.helpers.memory import initialize_memory
from tests.helpers.platforms import requires_project_memory

pytestmark = requires_project_memory


@pytest.fixture
def source(tmp_path):
    root = initialize_memory(tmp_path)
    root.write_bytes(b"# Project memory\n\n- Keep logs.\n")
    snapshot = capture_snapshot(tmp_path)
    entry = Permission.issue(
        snapshot.lesson_matcher.sections[0], "attempt", "proposal", "Logs"
    )
    return snapshot, entry, tmp_path / ".crewplane/memory-state/permissions.json"


@pytest.mark.parametrize("existing", [False, True])
def test_first_grant_requires_private_state_directory(source, monkeypatch, existing):
    snapshot, entry, path = source
    if existing:
        path.parent.mkdir()
        path.parent.chmod(0o777)
    state = Permissions.read(snapshot)
    mkdir = os.mkdir

    def ignore_mode(name, mode, dir_fd):
        mkdir(name, mode, dir_fd=dir_fd)
        path.parent.chmod(0o777)

    with monkeypatch.context() as patch:
        patch.setattr(os, "mkdir", ignore_mode)
        patch.setattr(permissions, "is_drvfs", Mock(return_value=True), raising=False)
        with pytest.raises(PermissionError):
            state.persist(snapshot, [entry], Mock())
    assert not path.exists()
    assert path.parent.exists() == existing
    assert Permissions.read(snapshot) == state


def test_missing_is_read_only_and_revisions_ignore_only_line_shifts(source):
    snapshot, entry, path = source
    empty = Permissions.read(snapshot)
    assert not empty.entries and not path.parent.exists()
    probe = snapshot.project_root / "private"
    probe.mkdir(mode=0o700)
    if probe.stat().st_mode & 0o077:
        with pytest.raises(PermissionError, match="private directory"):
            empty.persist(snapshot, [entry], Mock())
        assert not path.parent.exists()
        assert Permissions.read(snapshot) == empty
        # Exercise revision matching even when local storage cannot be private.
        state = replace(empty, entries=(entry,))
    else:
        state = empty.persist(snapshot, [entry], Mock())
        assert Permissions.read(snapshot) == state
        assert b"Keep logs" not in path.read_bytes()
        assert path.stat().st_mode & 0o077 == path.parent.stat().st_mode & 0o077 == 0
    root = snapshot.project_root / ".crewplane/memory/MEMORY.md"
    root.write_bytes(b"# Project memory\n\n- Other.\n\n- Keep logs.\n")
    current = capture_snapshot(snapshot.project_root)
    assert state.matching(current) == {
        current.lesson_matcher.sections[-1].identity: entry
    }
    root.write_bytes(b"# Project memory\n\n- Keep logs.\n\n- **Keep logs.**\n")
    current = capture_snapshot(snapshot.project_root)
    assert len(state.matching(current)) == 1
    assert (
        len(
            current.lesson_matcher.find_equivalent_copies(
                current.lesson_matcher.sections[0]
            )
        )
        == 2
    )
    for data in [
        b"- Keep logs.\n- Keep logs.\n",
        b"- Keep logs.\n\n  ## Tests\n",
        b"- Keep logs!\n",
    ]:
        root.write_bytes(data)
        assert not state.matching(capture_snapshot(snapshot.project_root))
    root.write_bytes(snapshot.files[0].data)
    root.rename(root.with_name("other.md"))
    assert not state.matching(capture_snapshot(snapshot.project_root))


@pytest.mark.race
def test_extraction_snapshot_cannot_retire_a_later_issuance(source, monkeypatch):
    original, entry, _ = source
    project = original.project_root
    root = project / ".crewplane/memory/MEMORY.md"
    root.write_bytes(b"# Project memory\n")

    def publish_after_capture(path):
        baseline = capture_snapshot(path)
        root.write_bytes(original.root_file.data)
        Permissions.read(original).persist(original, [entry], Mock())
        return baseline

    monkeypatch.setattr(permissions, "capture_snapshot", publish_after_capture)
    observation = permissions.PermissionObservation.capture(project)

    assert not observation.snapshot.lesson_matcher.sections
    assert observation.matching == {}
    assert not observation.lost_issuance_ids
    assert Permissions.read(original).entries == (entry,)


def test_single_active_scope_switches_only_on_confirmed_grant(source):
    snapshot, entry, path = source
    checkout = ("/project/.git", "refs/heads/main", "a" * 40)
    main = replace(snapshot, checkout=checkout)
    first = Permissions.read(main).persist(main, [entry], Mock())
    other_commit = replace(main, checkout=(*checkout[:2], "c" * 40))
    assert Permissions.read(other_commit) == first
    before = path.read_bytes()
    for other in [
        replace(main, directory=(1, 2)),
        replace(main, checkout=("/other/.git", *checkout[1:])),
        replace(main, checkout=(checkout[0], "detached", checkout[-1])),
        replace(main, checkout=(checkout[0], "refs/heads/feature", checkout[-1])),
    ]:
        assert not Permissions.read(other).entries
    assert path.read_bytes() == before
    Permissions.read(other).persist(other, [entry], Mock())
    assert not Permissions.read(main).entries


@pytest.mark.parametrize(
    "change",
    [
        "duplicate",
        "issuance",
        "unsafe",
        "topic",
        "key",
        "corrupt",
        "oversized",
        "unknown",
        "scope",
        "type",
        "nested",
    ],
)
def test_invalid_state_is_not_overwritten(source, change):
    snapshot, entry, path = source
    old = Permissions.read(snapshot).persist(snapshot, [entry], Mock())
    data = json.loads(path.read_bytes())
    item = data["permissions"][0]
    match change:
        case "duplicate":
            data["permissions"].append(item)
        case "issuance":
            data["permissions"].append({**item, "path": "logs.md"})
        case "unsafe":
            item["path"] = "../unsafe.md"
        case "topic":
            item["topic"] = "bad\nlabel"
        case "unknown":
            data["version"] = 1
        case "scope":
            data["checkout"] = []
        case "type":
            data["directory"][0] = True
    bad = {
        "key": path.read_bytes().replace(b'"topic":', b'"topic":"a","topic":'),
        "corrupt": b"{",
        "oversized": b" " * (permissions.LIMIT + 1),
        "nested": b"[" * 2000,
    }.get(change, json.dumps(data).encode())
    path.write_bytes(bad)
    assert (
        permissions.PermissionObservation.capture(snapshot.project_root).matching
        is None
    )
    with pytest.raises(ValueError):
        Permissions.read(snapshot)
    with pytest.raises(ValueError):
        old.persist(snapshot, [], Mock())
    assert path.read_bytes() == bad


@pytest.mark.parametrize("kind", ["directory", "parent", "symlink", "hardlink", "fifo"])
def test_unsafe_file_or_directory_is_never_followed(source, kind):
    snapshot, _, path = source
    outside = snapshot.project_root / "elsewhere"
    if kind == "parent":
        outside.mkdir()
        path.parent.symlink_to(outside)
    else:
        path.parent.mkdir()
        outside.write_bytes(b"secret")
        match kind:
            case "directory":
                path.mkdir()
            case "symlink":
                path.symlink_to(outside)
            case "hardlink":
                path.hardlink_to(outside)
            case "fifo":
                os.mkfifo(path)
    assert (
        permissions.PermissionObservation.capture(snapshot.project_root).matching
        is None
    )
    with pytest.raises((OSError, ValueError)):
        Permissions.read(snapshot)
    if kind == "parent":
        assert not list(outside.iterdir())
    else:
        assert outside.read_bytes() == b"secret"


def test_capacity_and_interrupted_replacement_keep_the_last_complete_file(
    source, monkeypatch
):
    snapshot, entry, path = source
    entries = tuple(
        Permission(
            path=f"deployment/services/service-{index}/checks.md",
            revision=digest_payload(index),
            issuance_id=digest_payload(("issued", index)),
            topic="Production release checks and rollback",
            replaced=digest_payload(("target", index)),
        )
        for index in range(256 * 5)
    )
    state = Permissions.read(snapshot).persist(snapshot, entries, Mock())
    assert Permissions.read(snapshot) == state
    before = path.read_bytes()
    assert len(before) < permissions.LIMIT
    monkeypatch.setattr(permissions, "LIMIT", len(before))
    with pytest.raises(PermissionCapacity):
        state.persist(snapshot, (*entries, entry), Mock())
    with pytest.raises(PermissionError):
        state.persist(snapshot, (), Mock(side_effect=PermissionError))
    assert path.read_bytes() == before
    state.persist(snapshot, (entry,), Mock())
    with pytest.raises(ValueError):
        state.persist(snapshot, (), Mock())
    assert Permissions.read(snapshot).entries == (entry,)


def test_parent_swapped_after_read_is_rejected(source):
    snapshot, entry, path = source
    path.parent.mkdir()
    state = Permissions.read(snapshot)
    path.parent.rename(path.parent.with_name("old"))
    path.parent.mkdir()
    with pytest.raises(ValueError):
        state.persist(snapshot, (entry,), Mock())
    assert not path.exists()


def test_bound_references_scope_and_headings_contribute_to_permission(source):
    snapshot, _, _ = source
    root = snapshot.project_root / ".crewplane/memory/MEMORY.md"
    authored = (
        b"# Deployment for [environment]\n\nOnly on Linux with [tools].\n\n"
        b"Staging\n-------\n\n- Keep [logs].\n\n[logs]: ./production.md\n"
        b"[environment]: staging.md\n[tools]: linux.md\n[unused]: other.md\n"
    )
    root.write_bytes(authored)
    baseline = capture_snapshot(snapshot.project_root)
    (lesson,) = baseline.lesson_matcher.sections
    entry = Permission.issue(lesson, "attempt", "proposal", None)
    state = Permissions.read(baseline).persist(baseline, [entry], Mock())
    assert lesson.encoder_text == "- Keep [logs].\n\n[LOGS]: <./production.md>"
    for old, new in (
        (b"production.md", b"staging.md"),
        (b"staging.md", b"production.md"),
        (b"linux.md", b"toolchain.md"),
        (b"Linux", b"macOS"),
        (b"Staging", b"Production"),
        (b"Deployment", b"Testing"),
    ):
        root.write_bytes(authored.replace(old, new))
        assert not state.matching(capture_snapshot(snapshot.project_root))
    root.write_bytes(authored.replace(b"other.md", b"extra.md"))
    assert state.matching(capture_snapshot(snapshot.project_root))

    peer = b"- Check the settings.\n  > See [unused].\n\n"
    root.write_bytes(authored.replace(b"- Keep [logs].", peer + b"- Keep [logs]."))
    assert state.matching(capture_snapshot(snapshot.project_root))


def test_corrupt_state_preserves_markdown_and_reports_the_problem(source):
    import asyncio

    from crewplane.artifacts.memory.writer import save_lessons
    from crewplane.cli.memory.learning_report import render_learning
    from tests.helpers.memory import learning_outcome

    snapshot, _, path = source
    path.parent.mkdir()
    path.write_bytes(b"{")
    results = snapshot.project_root / "result"
    results.mkdir()
    pending = learning_outcome(snapshot, results)
    final = asyncio.run(save_lessons(snapshot, pending, results))
    assert final.permission_issue == "unavailable"
    assert final.proposals[0].disposition == "unsaved"
    assert "permissions.json" in render_learning(final)
    assert path.read_bytes() == b"{"
    assert capture_snapshot(snapshot.project_root).manifest == snapshot.manifest

import asyncio
import shutil
from dataclasses import replace
from threading import Event
from unittest.mock import Mock, call

import pytest

from crewplane.artifacts.memory import (
    organizer,
    publication_io,
    publication_recovery,
    writer,
)
from crewplane.artifacts.memory.lesson_metadata import verified_section_topics
from crewplane.artifacts.memory.locking import memory_lock
from crewplane.artifacts.memory.organizer_links import rewrite_links
from crewplane.artifacts.memory.organizer_plan import Move, choose_move, plan_move
from crewplane.artifacts.memory.publication_journal import read_journal
from crewplane.artifacts.memory.reports import read_outcome, save_outcome
from crewplane.artifacts.memory.snapshot import capture_snapshot
from crewplane.cli.memory.learning_report import render_learning
from crewplane.cli.memory.preflight import search_memory
from crewplane.cli.memory.setup_project import initialize_directory
from crewplane.core.config import MemorySettings
from crewplane.core.memory.markdown import parse_markdown
from crewplane.core.memory.models import digest_payload
from crewplane.core.memory.sections import section_markdown
from tests.helpers.memory import learning_outcome, memory_bullet
from tests.helpers.memory_publication import save_topic
from tests.helpers.platforms import requires_project_memory

pytestmark = requires_project_memory


def test_rewriting_relative_links_preserves_the_commonmark_title():
    original = 'See [runbook](checks/log.txt "Queue\noperations").\n'

    rewritten = rewrite_links(
        original, "MEMORY.md", "topics/queues.md", Mock(return_value=None)
    )

    assert rewritten == 'See [runbook](../checks/log.txt "Queue\noperations").\n'


def test_rewrite_checks_relative_targets_in_order_and_rechecks_references():
    original = (
        "[root](/root#%FF) [external](https://example.org/#%FF) "
        "[local](old.md?view=full#step%2B1) [guide][ref]\n\n"
        "[ref]: guide.md#intro\n"
    )
    find_moved = Mock(side_effect=[None, "new topic.md", None])

    rewritten = rewrite_links(original, "MEMORY.md", "MEMORY.md", find_moved)

    assert rewritten == original.replace("old.md", "new%20topic.md")
    assert find_moved.call_args_list == [
        call("guide.md", "intro"),
        call("old.md", "step+1"),
        call("guide.md", "intro"),
    ]


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("[ref]: guide.md#%FF\n", "A reference link destination"),
        ('<span style="background:url(guide.md#%FF)">Guide</span>', "An inline CSS"),
    ],
)
def test_relocation_rejects_unsafe_targets_before_fragment_lookup(text, error):
    find_moved = Mock()

    with pytest.raises(ValueError, match=error):
        rewrite_links(text, "MEMORY.md", "topics/new.md", find_moved)

    find_moved.assert_not_called()


def inventory_for(snapshot):
    return {
        file.path: section_markdown(file.path, file.data) for file in snapshot.files
    }


def topic_key(section):
    return section.path, digest_payload(section.content)


def saved_move(snapshot, inventory):
    from crewplane.artifacts.memory.permissions import Permissions

    topics = verified_section_topics(
        snapshot, Permissions.read(snapshot).matching(snapshot)
    )
    return choose_move(snapshot, inventory, snapshot.root_path, topics)


def test_existing_topic_accepts_only_exact_verified_revision(tmp_path):
    root = initialize_directory(tmp_path)
    destination = root.with_name("thumbnails.md")
    destination.write_bytes(b"# Thumbnails\n")
    root.write_bytes(
        root.read_bytes() + b"\n- Expire idle logins after twelve hours.\n"
    )
    results, saved = save_topic(
        tmp_path, "Expiration", "Thumbnails", "Keep image previews for one week."
    )
    snapshot = capture_snapshot(tmp_path)

    move = saved_move(snapshot, inventory_for(snapshot))

    assert move is not None and move.destination == destination.name
    assert [section.markdown for section in move.sections] == [
        saved.proposals[0].markdown
    ]


def test_move_ignores_project_memory_title_as_parent_topic_regardless_of_case(tmp_path):
    root = initialize_directory(tmp_path)
    root.write_bytes(b"# pRoJeCt MeMoRy\n\n- Keep this here.\n")
    root.with_name("project-memory.md").write_bytes(b"# Existing topic\n")
    snapshot = capture_snapshot(tmp_path)

    assert choose_move(snapshot, inventory_for(snapshot), root.name, {}) is None


def test_move_skips_ambiguous_destination_and_keeps_equal_groups_in_source_order(
    tmp_path,
):
    root = initialize_directory(tmp_path)
    root.write_bytes(
        b"# Project memory\n\n- Check both.\n- Check first.\n- Check second.\n"
    )
    for path in ("blocked.md", "alt/blocked.md", "zeta.md", "alpha.md"):
        destination = root.parent / path
        destination.parent.mkdir(exist_ok=True)
        destination.write_bytes(b"- Existing procedure.\n")
    snapshot = capture_snapshot(tmp_path)
    inventory = inventory_for(snapshot)
    topics = {
        topic_key(section): topic
        for section, topic in zip(
            inventory[root.name], ("Blocked", "Zeta", "Alpha"), strict=True
        )
    }

    move = choose_move(snapshot, inventory, root.name, topics)

    assert move is not None and move.destination == "zeta.md"
    assert [section.markdown for section in move.sections] == ["- Check first."]


@pytest.mark.parametrize(
    ("source", "characters", "sections", "group_size", "existing", "moves"),
    [
        ("MEMORY.md", 12_000, 4, 4, False, False),
        ("MEMORY.md", 12_001, 4, 4, False, True),
        ("MEMORY.md", 1_000, 19, 4, False, False),
        ("MEMORY.md", 1_000, 20, 4, False, True),
        ("MEMORY.md", 12_001, 3, 3, False, False),
        ("MEMORY.md", 200, 1, 1, True, True),
        ("notes.md", 28_000, 4, 4, False, False),
        ("notes.md", 28_001, 4, 4, False, True),
        ("notes.md", 28_000, 1, 1, True, False),
        ("notes.md", 28_001, 1, 1, True, True),
        ("topics/queues.md", 28_001, 1, 1, True, False),
        ("topics/queues.md", 28_001, 4, 4, False, False),
    ],
)
def test_topic_filing_uses_exact_character_item_and_group_thresholds(
    tmp_path, source, characters, sections, group_size, existing, moves
):
    root = initialize_directory(tmp_path)
    text = (
        "\n".join(f"- Lesson {index}: remember this." for index in range(sections))
        + " "
    )
    source_path = root.parent / source
    source_path.parent.mkdir(exist_ok=True)
    source_path.write_bytes((text + "é" * (characters - len(text))).encode())
    if existing:
        root.with_name("queues.md").write_bytes(b"- Existing procedure.\n")
    snapshot = capture_snapshot(tmp_path)
    inventory = inventory_for(snapshot)
    topics = {
        topic_key(section): "Queues" for section in inventory[source][:group_size]
    }

    move = choose_move(snapshot, inventory, root.name, topics)

    assert (move is not None) is moves
    if move is not None:
        assert (move.source, move.destination) == (source, "queues.md")
        assert len(move.sections) == group_size


def test_distinct_verified_labels_with_the_same_slug_cannot_pool_the_threshold(
    tmp_path,
):
    root = initialize_directory(tmp_path)
    root.write_bytes("".join(f"- Action {index}.\n" for index in range(20)).encode())
    snapshot = capture_snapshot(tmp_path)
    inventory = inventory_for(snapshot)
    topics = {
        topic_key(section): topic
        for section, topic in zip(
            inventory[root.name][:4], ("C++", "C++", "C#", "C#"), strict=True
        )
    }

    assert choose_move(snapshot, inventory, root.name, topics) is None


@pytest.mark.parametrize("repair_destination", [False, True])
def test_plan_only_reuses_destination_parse_when_final_bytes_match(
    tmp_path, repair_destination
):
    root, guide, inbound, results, saved, _ = setup_move(tmp_path)
    if repair_destination:
        guide.write_bytes(
            guide.read_bytes() + b"\nSee [stop](../MEMORY.md#graceful-stop).\n"
        )
    snapshot = capture_snapshot(tmp_path)
    inventory = {f.path: section_markdown(f.path, f.data) for f in snapshot.files}
    original_inventory = inventory.copy()
    move = saved_move(snapshot, inventory)
    assert move is not None
    parsed = {}

    replacements, find_moved = plan_move(snapshot, move, inventory, parsed)

    assert inventory == original_inventory
    assert list(replacements) == [file.path for file in snapshot.files]
    assert find_moved(root.name, "graceful-stop") == move.destination
    assert b"### Graceful stop" not in replacements[move.source]
    assert b"### Graceful stop" in replacements[move.destination]
    assert b"topics/queues.md?view=" in replacements[inbound.name]
    if repair_destination:
        assert b"[stop](queues.md#graceful-stop)" in replacements[move.destination]
        assert parsed == {}
    else:
        assert parsed == {
            move.destination: section_markdown(
                move.destination, replacements[move.destination]
            )
        }
    assert capture_snapshot(tmp_path) == snapshot


def test_move_preserves_utf8_signatures_without_copying_them_into_bullets(tmp_path):
    root = initialize_directory(tmp_path)
    root.write_bytes("- Move this.\n- Keep this.\n".encode("utf-8-sig"))
    topic = root.with_name("topic.md")
    topic.write_bytes("- Existing rule.\n".encode("utf-8-sig"))
    snapshot = capture_snapshot(tmp_path)
    inventory = inventory_for(snapshot)
    move = Move(root.name, topic.name, inventory[root.name][:1])
    parsed = {}

    replacements, _ = plan_move(snapshot, move, inventory, parsed)

    assert replacements[root.name] == "- Keep this.\n".encode("utf-8-sig")
    assert replacements[topic.name] == topic.read_bytes() + b"\n\n- Move this.\n"
    assert parsed[topic.name] == section_markdown(topic.name, replacements[topic.name])


def test_plan_validates_destination_before_removal_and_does_not_publish_failed_parse(
    tmp_path,
):
    root, _, _, results, saved, _ = setup_move(tmp_path)
    snapshot = capture_snapshot(tmp_path)
    inventory = {f.path: section_markdown(f.path, f.data) for f in snapshot.files}
    move = saved_move(snapshot, inventory)
    assert move is not None
    unremovable = replace(
        move, sections=tuple(s.model_copy(update={"line": 1}) for s in move.sections)
    )
    parsed = {}

    with pytest.raises(
        ValueError, match="Copying lessons would change existing destination sections"
    ):
        plan_move(
            snapshot,
            unremovable,
            {**inventory, move.destination: ()},
            parsed,
        )
    with pytest.raises(ValueError, match="Section boundaries cannot be preserved"):
        plan_move(snapshot, unremovable, inventory, parsed)
    assert parsed == {}
    assert capture_snapshot(tmp_path) == snapshot


def test_move_to_existing_topic_keeps_distinct_platform_qualifications(tmp_path):
    root = initialize_directory(tmp_path)
    topic = root.with_name("queues.md")
    original = b"- Only on Linux, use the Linux service manager.\n"
    topic.write_bytes(original)
    results, saved = save_topic(
        tmp_path,
        "macos-queue",
        "Queues",
        "Use the macOS queue service.\n  Never use it on Linux.",
    )

    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))

    assert report.organization_status == "succeeded"
    assert report.proposals[0].actual_paths == (str(topic),)
    assert topic.read_bytes().startswith(original)
    assert "Never use it on Linux." in topic.read_text()
    assert "macOS" not in root.read_text()


def setup_move(root, include_duplicate=False, source_transform=None, current_body=None):
    path = initialize_directory(root)
    guide = path.parent / "topics/queues.md"
    guide.parent.mkdir()
    guide.write_bytes(b"# Queues\n\n- Existing authored procedure.\n")
    body = (
        "Linux only. Use \x60items[0]\x60 and read [proof](checks/log.txt).\n\n"
        "### Graceful stop\n\n~~~md\n[example](unchanged)\n[example]: literal.md\n~~~"
    ).replace(r"\x60", chr(96))
    if source_transform:
        body = source_transform(body)
    save_topic(root, "graceful-stop", "Queues", body)
    if include_duplicate:
        _, existing = save_topic(root, "Existing cleanup", "Queues")
    inbound = path.with_name("handbook.md")
    inbound.write_bytes(
        b"- See [stop](MEMORY.md?view=docs:full%20page#graceful-stop).\n"
    )
    results = root / "results"
    results.mkdir()
    snapshot = capture_snapshot(root)
    pending = learning_outcome(snapshot, results, "Queue cleanup", "Queues")
    if current_body:
        proposal = pending.proposals[0].model_copy(
            update={"markdown": memory_bullet(current_body)}
        )
        pending = pending.model_copy(update={"proposals": (proposal,)})
    if include_duplicate:
        duplicate = existing.proposals[0].model_copy(
            update={"disposition": "duplicate", "actual_paths": (str(path),)}
        )
        pending = pending.model_copy(
            update={"proposals": (*pending.proposals, duplicate)}
        )
    saved = asyncio.run(writer.save_lessons(snapshot, pending, results))
    assert saved.proposals[0].disposition == "saved"
    return path, guide, inbound, results, saved, pending


@pytest.mark.parametrize("can_reconcile", [True, False])
def test_preflight_capture_failure_keeps_only_verified_locations(
    tmp_path, monkeypatch, can_reconcile
):
    path, guide, _, results, saved, _ = setup_move(tmp_path)
    before = path.read_bytes(), guide.read_bytes()
    monkeypatch.setattr(
        organizer.PermissionObservation, "capture", Mock(side_effect=OSError)
    )
    if not can_reconcile:
        monkeypatch.setattr(organizer, "reconcile_append", Mock(side_effect=ValueError))

    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))

    assert report.organization_status == "deferred"
    proposal = report.proposals[0]
    assert proposal.disposition == "saved"
    assert proposal.actual_paths == ((str(path),) if can_reconcile else ())
    assert proposal.last_confirmed_paths == (str(path),)
    assert (path.read_bytes(), guide.read_bytes()) == before


@pytest.mark.parametrize("edited", [False, True])
def test_organization_parses_and_verifies_locations_off_the_event_loop(
    tmp_path, monkeypatch, edited
):
    from threading import get_ident

    from crewplane.artifacts.memory import snapshot

    path, _, _, results, saved, _ = setup_move(tmp_path)
    if edited:
        path.write_bytes(
            path.read_bytes().replace(saved.proposals[0].markdown.encode(), b"")
        )
    observation = organizer.PermissionObservation(capture_snapshot(tmp_path))
    monkeypatch.setattr(
        organizer.PermissionObservation, "capture", Mock(return_value=observation)
    )
    loop_thread = get_ident()
    parse = snapshot.section_markdown
    verify = organizer.PublicationLocations.verify_outcome

    def parse_in_worker(*args):
        assert get_ident() != loop_thread
        return parse(*args)

    def verify_in_worker(locations, outcome):
        assert get_ident() != loop_thread
        return verify(locations, outcome)

    if not edited:
        monkeypatch.setattr(snapshot, "section_markdown", parse_in_worker)
    monkeypatch.setattr(
        organizer.PublicationLocations, "verify_outcome", verify_in_worker
    )
    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))

    assert report.organization_status == ("deferred" if edited else "succeeded")


@pytest.mark.parametrize("replacement", ["", "- Unrelated change.\n"])
def test_filing_rejects_unrelated_changes_even_without_a_grant(
    tmp_path, monkeypatch, replacement
):
    from crewplane.artifacts.memory import organizer_plan

    path, guide, inbound, results, saved, _ = setup_move(tmp_path)
    before = path.read_bytes(), guide.read_bytes(), inbound.read_bytes()
    journal = read_journal(results)

    def corrupt_repair(text, source, destination, find_moved):
        if source == inbound.name:
            return replacement
        return rewrite_links(text, source, destination, find_moved)

    monkeypatch.setattr(organizer_plan, "rewrite_links", corrupt_repair)
    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))

    assert report.organization_status == "failed"
    assert report.permission_issue is None
    assert report.proposals[0].actual_paths == (str(path),)
    assert read_journal(results) == journal
    assert (path.read_bytes(), guide.read_bytes(), inbound.read_bytes()) == before


@pytest.mark.parametrize("stage", ["copy", "links", "remove"])
def test_interruption_after_each_move_write_never_grants_from_a_partial_move(
    tmp_path, monkeypatch, stage
):
    from crewplane.artifacts.memory.permissions import Permissions

    root, destination, inbound, results, saved, _ = setup_move(tmp_path)
    original = root.read_bytes()
    publish = organizer.publish_operation

    def interrupt(fd, snapshot, operation, payload, enabled):
        publish(fd, snapshot, operation, payload, enabled)
        if operation.stage == stage:
            raise OSError("Interrupted before observation.")

    monkeypatch.setattr(organizer, "publish_operation", interrupt)
    result = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    assert result.proposals[0].disposition == "saved"
    assert result.organization_status == (
        "succeeded" if stage == "remove" else "unconfirmed"
    )
    assert result.permission_issue == "interrupted"
    assert "issued no new permissions" in render_learning(result)
    assert saved.proposals[0].markdown.encode() in destination.read_bytes()
    assert (b"topics/queues.md" in inbound.read_bytes()) == (stage != "copy")
    assert (root.read_bytes() == original) == (stage != "remove")
    assert not Permissions.read(capture_snapshot(tmp_path)).entries
    destination.unlink()
    root.write_bytes(original)
    assert not Permissions.read(capture_snapshot(tmp_path)).entries


@pytest.mark.race
@pytest.mark.parametrize(
    "change", ["delete", "rename", "disable", "prune-delete", "retirement-denied"]
)
def test_filing_revocation_rechecks_saved_location(tmp_path, monkeypatch, change):
    from crewplane.artifacts.memory import permissions
    from crewplane.artifacts.memory.lesson_update import authorize_updates
    from crewplane.core.memory.lesson_comparison import SectionRevision

    root, destination, _, results, saved, pending = setup_move(tmp_path)
    before = destination.read_bytes()
    original = root.read_bytes()
    snapshot = capture_snapshot(tmp_path)
    section = next(
        s for s in snapshot.sections_by_path[root.name] if "Queue cleanup" in s.markdown
    )
    update = pending.proposals[0].model_copy(
        update={
            "operation": "update",
            "target": SectionRevision.capture(section),
            "markdown": "- Drain queues.",
        }
    )
    batch = pending.model_copy(update={"proposals": (update,)})

    def authorize(current):
        matching = permissions.Permissions.read(current).matching(current)
        return authorize_updates(batch, matching).proposals[0]

    issued = authorize(snapshot).permission_id
    assert issued is not None
    if change == "prune-delete":
        root.write_bytes(root.read_bytes().replace(b"Linux only.", b"On Linux."))
    moved = root.with_name("renamed.md")
    persist = permissions.guarded_write_bytes
    enabled = True

    def change_source(fd, name, data, replace, guard):
        nonlocal enabled
        retry = (
            Mock(side_effect=PermissionError)
            if change == "retirement-denied"
            else persist
        )
        monkeypatch.setattr(permissions, "guarded_write_bytes", retry)
        if change == "disable":
            enabled = False
        elif change == "rename":
            root.rename(moved)
        else:
            root.unlink()
        persist(fd, name, data, replace, guard)

    monkeypatch.setattr(permissions, "guarded_write_bytes", change_source)
    report = asyncio.run(
        organizer.organize_lessons(tmp_path, results, saved, lambda: enabled)
    )
    assert destination.read_bytes() == before
    assert report.counts()["saved_count"] == 1
    (lesson,) = report.proposals
    if change == "disable":
        assert report.organization_status == "deferred"
        assert "disabled" in report.organization_reason
        assert lesson.actual_paths == (str(root),)
    elif change == "rename":
        assert lesson.actual_paths == lesson.last_confirmed_paths == (str(moved),)
    else:
        assert lesson.actual_paths == ()
        assert lesson.last_confirmed_paths == (str(root),)
        assert lesson.reason == "current_location_unconfirmed"
    assert report.permission_issue is None
    assert report.permission_retirement_failed is (change == "retirement-denied")
    if change == "retirement-denied":
        assert issued in {
            p.issuance_id for p in permissions.Permissions.read(snapshot).entries
        }
        return
    if change == "disable":
        assert authorize(capture_snapshot(tmp_path)).permission_id == issued
        return
    if change == "rename":
        moved.rename(root)
    else:
        root.write_bytes(original)
    restored = authorize(capture_snapshot(tmp_path))
    assert restored.reason == "replacement_permission_unavailable"
    assert restored.permission_id is None


@pytest.mark.race
@pytest.mark.parametrize(
    "change", ["delete", "rename", "unrelated", "retirement-denied"]
)
def test_filing_grant_failure_refreshes_destination(tmp_path, monkeypatch, change):
    import json

    from crewplane.artifacts.memory import permissions
    from crewplane.artifacts.memory.lesson_update import authorize_updates
    from crewplane.core.memory.lesson_comparison import SectionRevision

    topic = initialize_directory(tmp_path).with_name("checks.md")
    topic.write_bytes(b"# Checks\n")
    prior, lesson = save_topic(tmp_path, "checks", "Checks", "Verify the lease.")
    filed = asyncio.run(organizer.organize_lessons(tmp_path, prior, lesson))
    assert filed.proposals[0].actual_paths == (str(topic),)
    original = topic.read_bytes()
    _, destination, _, results, saved, pending = setup_move(tmp_path)
    moved = destination.with_name("renamed.md")
    persist = permissions.guarded_write_bytes
    denied = change == "retirement-denied"

    def change_before_grant(fd, name, data, replace, guard):
        entries = json.loads(data)["permissions"]
        if any(entry["path"] == "topics/queues.md" for entry in entries):
            assert saved.proposals[0].markdown.encode() in destination.read_bytes()
            topic.unlink()
            if change == "rename":
                destination.rename(moved)
            elif change == "delete":
                destination.unlink()
            if denied:
                monkeypatch.setattr(
                    permissions,
                    "guarded_write_bytes",
                    Mock(side_effect=PermissionError),
                )
        persist(fd, name, data, replace, guard)

    monkeypatch.setattr(permissions, "guarded_write_bytes", change_before_grant)
    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    assert report.permission_issue == "grant_failed"
    assert report.organization_status == "succeeded"
    assert report.counts()["saved_count"] == 1
    (lesson,) = report.proposals
    location = moved if change == "rename" else destination
    assert lesson.actual_paths == (() if change == "delete" else (str(location),))
    assert lesson.last_confirmed_paths == (str(location),)
    if change == "delete":
        assert lesson.reason == "current_location_unconfirmed"
    assert not topic.exists()
    assert report.permission_retirement_failed is denied
    if denied:
        rendered = render_learning(report)
        assert "could not save new permissions" in rendered
        assert "could not retire old permissions" in rendered
        return

    topic.write_bytes(original)
    restored = capture_snapshot(tmp_path)
    (section,) = restored.sections_by_path[topic.name]
    update = pending.proposals[0].model_copy(
        update={
            "operation": "update",
            "target": SectionRevision.capture(section),
            "intended_path": str(topic),
            "markdown": "- Verify both leases.",
        }
    )
    batch = pending.model_copy(update={"proposals": (update,)})
    matching = permissions.Permissions.read(restored).matching(restored)
    blocked = authorize_updates(batch, matching).proposals[0]
    assert blocked.reason == "replacement_permission_unavailable"
    assert blocked.permission_id is None


@pytest.mark.race
@pytest.mark.parametrize("filing", [False, True], ids=["publication", "filing"])
@pytest.mark.parametrize("unrelated", [False, True])
def test_deleted_grant_after_sync_failure_stays_retired(
    tmp_path, monkeypatch, filing, unrelated
):
    import json

    from crewplane.artifacts.memory import permissions
    from crewplane.artifacts.memory.lesson_update import authorize_updates
    from crewplane.core.memory.lesson_comparison import SectionRevision

    root = initialize_directory(tmp_path)
    if unrelated:
        topic = root.with_name("checks.md")
        topic.write_bytes(b"# Checks\n")
        prior, lesson = save_topic(tmp_path, "checks", "Checks", "Verify the lease.")
        filed = asyncio.run(organizer.organize_lessons(tmp_path, prior, lesson))
        assert filed.proposals[0].actual_paths == (str(topic),)
    baseline = capture_snapshot(tmp_path)
    untouched = permissions.Permissions.read(baseline).matching(baseline)
    assert len(untouched) == int(unrelated)
    if filing:
        _, destination, _, results, saved, pending = setup_move(tmp_path)
        operation = organizer.organize_lessons(tmp_path, results, saved)
    else:
        destination = root
        results = tmp_path / "results"
        results.mkdir()
        pending = learning_outcome(baseline, results)
        operation = writer.save_lessons(baseline, pending, results)

    path = destination.relative_to(root.parent).as_posix()
    persist = permissions.guarded_write_bytes
    confirmed = b""

    def fail_after_replace(fd, name, data, replace, guard):
        nonlocal confirmed
        persist(fd, name, data, replace, guard)
        if any(entry["path"] == path for entry in json.loads(data)["permissions"]):
            confirmed = destination.read_bytes()
            destination.unlink()
            raise OSError("Directory synchronization failed")

    monkeypatch.setattr(permissions, "guarded_write_bytes", fail_after_replace)
    report = asyncio.run(operation)
    assert report.permission_issue == "grant_sync_failed"
    assert "durability is uncertain" in render_learning(report)
    assert report.counts()["saved_count"] == 1
    if filing:
        assert report.organization_status == "succeeded"
    (proposal,) = report.proposals
    assert proposal.actual_paths == ()
    assert proposal.last_confirmed_paths == (str(destination),)
    assert proposal.markdown.encode() in confirmed
    assert not report.permission_retirement_failed

    destination.write_bytes(confirmed)
    restored = capture_snapshot(tmp_path)
    matching = permissions.Permissions.read(restored).matching(restored)
    assert matching == untouched
    section = next(
        item
        for item in restored.sections_by_path[path]
        if item.markdown == proposal.markdown
    )
    update = pending.proposals[0].model_copy(
        update={
            "operation": "update",
            "target": SectionRevision.capture(section),
            "intended_path": str(destination),
            "markdown": "- Verify both leases.",
        }
    )
    batch = pending.model_copy(update={"proposals": (update,)})
    blocked = authorize_updates(batch, matching).proposals[0]
    assert blocked.reason == "replacement_permission_unavailable"
    assert blocked.permission_id is None


@pytest.mark.parametrize("failure", ["revoke", "grant"])
def test_organizer_permission_failure_is_separate_from_the_save(
    tmp_path, monkeypatch, failure
):
    from crewplane.artifacts.memory import permissions

    root, destination, inbound, results, saved, _ = setup_move(tmp_path)
    before = [path.read_bytes() for path in (root, destination, inbound)]
    persist = permissions.guarded_write_bytes

    def fail_state(fd, name, data, replace, guard):
        import json

        if bool(json.loads(data)["permissions"]) == (failure == "grant"):
            raise PermissionError
        persist(fd, name, data, replace, guard)

    monkeypatch.setattr(permissions, "guarded_write_bytes", fail_state)
    result = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    assert result.counts()["added_count"] == 1
    if failure == "revoke":
        assert result.permission_issue == "revocation_failed"
        assert result.organization_status == "deferred"
        assert [path.read_bytes() for path in (root, destination, inbound)] == before
    else:
        assert result.permission_issue == "grant_failed"
        assert result.organization_status == "succeeded"
        assert result.proposals[0].actual_paths == (str(destination),)
        assert not permissions.Permissions.read(capture_snapshot(tmp_path)).entries


@pytest.mark.parametrize(
    "interruption",
    [
        None,
        "denied",
        pytest.param("rename", marks=pytest.mark.race),
        pytest.param("relocate", marks=pytest.mark.race),
    ],
)
def test_move_preserves_bullet_scope_code_and_links_and_recovers_actual_locations(
    tmp_path, monkeypatch, interruption
):
    fail_before_removal = interruption is not None
    path, guide, inbound, results, saved, pending = setup_move(
        tmp_path, current_body="Keep [proof](checks/log.txt) for cleanup."
    )
    destination = guide
    if interruption == "rename":
        destination = guide.with_name("renamed.md")
    elif interruption == "relocate":
        destination = path.with_name("relocated.md")
    original = organizer.publish_operation

    def publish(fd, snapshot, operation, payload, learning_enabled):
        checkpoints = read_journal(results).operations
        stages = ["append", "copy", "links", "remove"]
        assert [op.stage for op in checkpoints] == stages
        next_index = stages.index(operation.stage)
        assert [op.observed for op in checkpoints] == [
            index < next_index for index in range(len(stages))
        ]
        if operation.stage == "remove":
            if interruption == "denied":
                raise PermissionError("blocked removal")
            if destination != guide:
                guide.rename(destination)
        original(fd, snapshot, operation, payload, learning_enabled)

    monkeypatch.setattr(organizer, "publish_operation", publish)
    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    assert report.organization_status == (
        "unconfirmed" if fail_before_removal else "succeeded"
    )
    text = destination.read_text()
    assert "[proof](../checks/log.txt)" in text
    assert "[example](unchanged)" in text
    assert "[example]: literal.md" in text
    assert "`items[0]`" in text
    moved = next(
        s
        for s in section_markdown(
            destination.relative_to(path.parent).as_posix(), destination.read_bytes()
        )
        if "### Graceful stop" in s.markdown
    )
    assert moved.scope == ""
    assert "Linux only." in moved.markdown
    assert (
        "[stop](topics/queues.md?view=docs:full%20page#graceful-stop)"
        in inbound.read_text()
    )
    expected = {str(path)} if fail_before_removal else set()
    if interruption != "relocate":
        expected.add(str(destination))
    if fail_before_removal:
        assert (
            destination.relative_to(tmp_path).as_posix() in report.organization_reason
        )
    assert set(report.proposals[0].actual_paths) == expected
    assert ("### Graceful stop" in path.read_text()) == fail_before_removal
    recovered = publication_recovery.reconcile_append(
        pending, tmp_path, read_journal(results)
    )
    assert set(recovered.proposals[0].actual_paths) == expected


def test_unreadable_recovery_journal_leaves_partial_move_unverified(
    tmp_path, monkeypatch
):
    path, guide, _, results, saved, _ = setup_move(tmp_path, include_duplicate=True)
    publish = organizer.publish_operation

    def stop_before_removal(fd, snapshot, operation, payload, learning_enabled):
        if operation.stage == "remove":
            raise PermissionError("blocked removal")
        publish(fd, snapshot, operation, payload, learning_enabled)

    def read_before_interruption(result_dir):
        journal = read_journal(result_dir)
        if any(op.observed for op in journal.operations[1:]):
            raise OSError("recovery journal unavailable")
        return journal

    monkeypatch.setattr(organizer, "publish_operation", stop_before_removal)
    monkeypatch.setattr(organizer, "read_journal", read_before_interruption)

    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))

    assert report.organization_status == "failed"
    assert report.permission_issue == "interrupted"
    assert "issued no new permissions" in render_learning(report)
    for affected in (path, guide):
        assert affected.relative_to(tmp_path).as_posix() in report.organization_reason
    appended, duplicate = report.proposals
    assert appended.disposition == "saved"
    assert appended.current_location_unconfirmed
    assert not appended.actual_paths
    assert duplicate.disposition == "duplicate"
    assert not duplicate.actual_paths
    assert appended.markdown.encode() in path.read_bytes()
    assert appended.markdown.encode() in guide.read_bytes()
    assert [op.observed for op in read_journal(results).operations] == [
        True,
        True,
        True,
        False,
    ]


@pytest.mark.race
def test_organizer_cancellation_drains_publication_under_writer_lock(
    tmp_path, monkeypatch
):
    path, guide, _, results, saved, _ = setup_move(tmp_path)
    entered, release = Event(), Event()
    publish = organizer.publish_operation

    def block_before_copy(fd, snapshot, operation, payload, learning_enabled):
        if operation.stage == "copy":
            entered.set()
            assert release.wait(10)
        publish(fd, snapshot, operation, payload, learning_enabled)

    monkeypatch.setattr(organizer, "publish_operation", block_before_copy)

    async def scenario():
        task = asyncio.create_task(organizer.organize_lessons(tmp_path, results, saved))
        try:
            assert await asyncio.to_thread(entered.wait, 10)
            after_cancel = asyncio.Event()
            task.cancel()
            asyncio.get_running_loop().call_soon(after_cancel.set)
            await after_cancel.wait()
            with pytest.raises(TimeoutError):
                async with memory_lock(
                    path.with_name(".writer.lock"), timeout_seconds=0
                ):
                    pytest.fail("Writer lock was released during publication.")
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 10)

    asyncio.run(scenario())

    assert all(op.observed for op in read_journal(results).operations)
    assert saved.proposals[0].markdown.encode() not in path.read_bytes()
    assert saved.proposals[0].markdown.encode() in guide.read_bytes()


def test_explicit_anchors_keep_incoming_links_and_their_targets_in_place(tmp_path):
    path, guide, inbound, results, saved, _ = setup_move(
        tmp_path,
        source_transform=lambda body: body + '\n\n<a name="legacy-stop"></a>',
    )
    inbound.write_bytes(b"- See [stop](MEMORY.md#legacy-stop).\n")
    before = {file: file.read_bytes() for file in (path, guide, inbound)}

    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))

    assert report.organization_status == "failed"
    assert report.proposals[0].actual_paths == (str(path),)
    assert {file: file.read_bytes() for file in before} == before


def test_sole_exception_moves_with_its_complete_instruction(tmp_path):
    path, guide, _, results, saved, _ = setup_move(
        tmp_path,
        source_transform=lambda body: (
            "Payment retry: retry charges only with an idempotency key.\n\n"
            "Never retry without an idempotency key.\n\n" + body
        ),
    )

    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    recall = asyncio.run(search_memory(tmp_path, "payment retry", MemorySettings()))

    assert report.organization_status == "succeeded"
    assert "Payment retry" not in path.read_text()
    (lecture,) = recall.selected
    assert lecture.path == guide.relative_to(path.parent).as_posix()
    assert "Never retry without an idempotency key." in lecture.content


@pytest.mark.parametrize(
    "html",
    [
        '<a ID="queue-cleanup"></a>',
        "<a name=queue-cleanup></a>",
        "<script>example</script> <span id=queue-cleanup></span>",
    ],
)
def test_destination_explicit_anchor_defers_move(tmp_path, html):
    path, guide, inbound, results, saved, _ = setup_move(
        tmp_path,
        current_body="Keep cleanup safe.\n\n### Queue cleanup\n\nCheck the lease.",
    )
    guide.write_text(guide.read_text() + f"\nExisting {html} target.\n")
    inbound.write_text("See [cleanup](MEMORY.md#queue-cleanup).\n")
    before = {file: file.read_bytes() for file in (path, guide, inbound)}

    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))

    assert report.organization_status == "failed"
    assert report.proposals[0].actual_paths == (str(path),)
    assert {file: file.read_bytes() for file in before} == before


@pytest.mark.race
def test_interrupted_removal_reports_no_active_location_after_checkout_switch(
    tmp_path, monkeypatch, isolated_git
):
    isolated_git.run_text(tmp_path, "init")
    isolated_git.run_text(
        tmp_path,
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "--allow-empty",
        "-m",
        "initial",
    )
    path, guide, _, results, saved, pending = setup_move(tmp_path)
    read = publication_io.read_contained_bytes
    switched_topic = b"# Queues\n\nDifferent checkout procedure.\n"

    def switch_during_readback(root, relative, limit):
        if relative.endswith("/MEMORY.md"):
            assert saved.proposals[0].markdown not in path.read_text()
            isolated_git.run_text(tmp_path, "checkout", "-b", "different")
            guide.write_bytes(switched_topic)
        return read(root, relative, limit)

    monkeypatch.setattr(publication_io, "read_contained_bytes", switch_during_readback)
    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    journal = read_journal(results)
    recovered = publication_recovery.reconcile_append(pending, tmp_path, journal)

    assert guide.read_bytes() == switched_topic
    assert saved.proposals[0].markdown not in path.read_text()
    for result in (report, recovered):
        assert result.organization_status == "unconfirmed"
        assert result.proposals[0].current_location_unconfirmed
        assert not result.proposals[0].actual_paths
        assert result.counts()["saved_count"] == 1
        assert result.counts()["manual_action_count"] == 0


def test_ambiguous_incoming_reference_leaves_confirmed_content_at_root(tmp_path):
    path, guide, inbound, results, saved, _ = setup_move(tmp_path)
    inbound.write_text("See [stop][one].\n\n[one]: MEMORY.md#graceful-stop\n")
    before = {p: p.read_bytes() for p in (path, guide, inbound)}
    outcome = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    assert outcome.organization_status == "failed"
    assert outcome.proposals[0].actual_paths == (str(path),)
    assert before == {p: p.read_bytes() for p in before}


def test_stationary_unrelated_references_do_not_block_organization(tmp_path):
    path, guide, inbound, results, saved, _ = setup_move(tmp_path)
    notes = path.with_name("notes.md")
    content = (
        b"# Notes\n\nSee [local procedure][local].\n\n"
        b'<figure style="background-image:url(runs/proof.png)">Local trace</figure>\n\n'
        b"[local]: MEMORY.md#project-memory\n[spec]: https://example.org/spec\n"
    )
    notes.write_bytes(content)

    outcome = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))

    assert outcome.organization_status == "succeeded"
    assert outcome.proposals[0].actual_paths == (str(guide),)
    assert "topics/queues.md?" in inbound.read_text()
    assert notes.read_bytes() == content


@pytest.mark.parametrize(
    "evidence",
    [
        '<figure style="background:url(MEMORY.md?view=full#graceful-stop)">Stop</figure>',
        "<style>.stop { background:url(MEMORY.md#graceful-stop) }</style>",
    ],
)
def test_stationary_css_reference_to_moved_heading_defers_organization(
    tmp_path, evidence
):
    path, guide, inbound, results, saved, _ = setup_move(tmp_path)
    inbound.write_text(f"# Handbook\n\n{evidence}\n", encoding="utf-8")
    before = {file: file.read_bytes() for file in (path, guide, inbound)}

    outcome = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))

    assert outcome.organization_status == "failed"
    assert outcome.proposals[0].actual_paths == (str(path),)
    assert {file: file.read_bytes() for file in before} == before


def test_move_repairs_incoming_link_using_case_insensitive_file_identity(tmp_path):
    path, guide, inbound, results, saved, _ = setup_move(tmp_path)
    alias = path.with_name("memory.md")
    if not alias.exists():
        pytest.skip("The test volume uses case-sensitive names.")
    assert path.samefile(alias)
    inbound.write_bytes(b"See [stop](memory.md#graceful-stop).\n")

    outcome = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))

    assert outcome.organization_status == "succeeded"
    assert "### Graceful stop" in guide.read_text()
    assert "### Graceful stop" not in path.read_text()
    assert inbound.read_bytes() == b"See [stop](topics/queues.md#graceful-stop).\n"


def test_plan_repairs_incoming_link_with_literal_plus_in_topic_path(tmp_path):
    path, guide, inbound, _, saved, _ = setup_move(tmp_path)
    source = path.with_name("ops+jobs.md")
    source.write_bytes(
        path.read_bytes().replace(saved.proposals[0].markdown.encode(), b"")
    )
    path.write_bytes(b"# Project memory\n")
    inbound.write_bytes(b"- See [stop](ops+jobs.md#graceful-stop).\n")
    snapshot = capture_snapshot(tmp_path)
    inventory = inventory_for(snapshot)
    move = Move(
        source.name, guide.relative_to(path.parent).as_posix(), inventory[source.name]
    )

    replacements, _ = plan_move(snapshot, move, inventory, {})

    assert b"### Graceful stop" in replacements[move.destination]
    assert b"### Graceful stop" not in replacements[move.source]
    assert (
        replacements[inbound.name] == b"- See [stop](topics/queues.md#graceful-stop).\n"
    )
    assert capture_snapshot(tmp_path) == snapshot


@pytest.mark.race
def test_recovery_clears_interrupted_source_copy_when_its_scope_changes(
    tmp_path, monkeypatch
):
    path, guide, _, results, saved, pending = setup_move(tmp_path)
    publish = organizer.publish_operation

    def stop_after_copy(fd, snapshot, operation, payload, learning_enabled):
        if operation.stage == "remove":
            current = path.read_bytes()
            lesson = saved.proposals[0].markdown.encode()
            path.write_bytes(
                current.replace(
                    lesson, b"- Production only: " + lesson.removeprefix(b"- ")
                )
            )
            raise PermissionError("blocked removal")
        publish(fd, snapshot, operation, payload, learning_enabled)

    monkeypatch.setattr(organizer, "publish_operation", stop_after_copy)
    organized = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    recovered = publication_recovery.reconcile_append(
        pending, tmp_path, read_journal(results)
    )

    assert (
        organized.organization_status == recovered.organization_status == "unconfirmed"
    )
    for report in (organized, recovered):
        assert report.counts()["saved_count"] == 1
        assert report.proposals[0].actual_paths == (str(guide),)


@pytest.mark.parametrize("changed_lesson", [False, True])
def test_recovery_checks_exact_moved_lesson_after_destination_edit(
    tmp_path, changed_lesson
):
    _, guide, _, results, saved, pending = setup_move(tmp_path)
    organized = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    assert organized.organization_status == "succeeded"
    proposal = saved.proposals[0]
    before = guide.read_bytes()
    if changed_lesson:
        before = before.replace(
            proposal.markdown.encode(),
            b"- Production only: " + proposal.markdown.encode().removeprefix(b"- "),
        )
    guide.write_bytes(
        before.replace(b"Existing authored procedure.", b"Edited authored procedure.")
    )

    recovered = publication_recovery.reconcile_append(
        pending, tmp_path, read_journal(results)
    )

    assert recovered.organization_status == "unconfirmed"
    assert recovered.proposals[0].disposition == "saved"
    expected = () if changed_lesson else (str(guide),)
    assert recovered.proposals[0].actual_paths == expected


@pytest.mark.race
def test_directory_deleted_before_organizer_lock_clears_reported_locations(
    tmp_path, monkeypatch
):
    path, _, _, results, saved, _ = setup_move(tmp_path, include_duplicate=True)
    lock = organizer.writer_lock

    def delete_then_lock(snapshot):
        assert [op.stage for op in read_journal(results).operations] == ["append"]
        shutil.rmtree(path.parent)
        return lock(snapshot)

    monkeypatch.setattr(organizer, "writer_lock", delete_then_lock)
    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))

    assert not path.parent.exists()
    assert report.organization_status == "failed"
    appended, duplicate = report.proposals
    assert appended.current_location_unconfirmed
    assert not appended.actual_paths
    assert duplicate.disposition == "duplicate"
    assert not duplicate.actual_paths
    assert report.counts()["saved_count"] == 1
    assert report.counts()["manual_action_count"] == 0


def test_organizer_preserves_literal_navigation_example(tmp_path):
    path, _, _, results, saved, _ = setup_move(tmp_path)
    example = "~~~md\n<!-- crewplane:topics -->\nexample text\n<!-- /crewplane:topics -->\n~~~"
    lesson = memory_bullet("Keep the literal navigation example.\n\n" + example)
    path.write_bytes(path.read_bytes() + ("\n" + lesson + "\n").encode())
    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    assert report.organization_status == "succeeded"
    assert lesson.encode() in path.read_bytes()
    assert path.read_bytes().count(b"<!-- crewplane:topics -->") == 1


def test_organization_preserves_procedure_after_unicode_separators(tmp_path):
    path, guide, _, results, saved, _ = setup_move(tmp_path)
    procedure = (
        "- Retained procedure: keep this sentence.\u2028\u2028\u2028\u2028\u2028Still here.\n\n"
        + "  ~~~text\n  Step one\n  Step two\n  Step three\n  ~~~\n"
    ).encode()
    path.write_bytes(path.read_bytes() + b"\n" + procedure)

    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))

    assert report.organization_status == "succeeded"
    assert procedure in path.read_bytes()
    assert b"<!-- crewplane:topics -->" not in path.read_bytes()
    assert b"<!-- crewplane:topics -->" not in guide.read_bytes()


def test_post_save_editor_removal_defers_organization(tmp_path):
    path, guide, _, results, saved, _ = setup_move(tmp_path)
    path.write_text(
        path.read_text().replace(saved.proposals[0].markdown, "Removed by editor.")
    )
    previous = path.read_bytes(), guide.read_bytes()
    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    assert report.organization_status == "deferred"
    assert (path.read_bytes(), guide.read_bytes()) == previous
    save_outcome(results, report)
    reopened = read_outcome(results)
    proposal = reopened.proposals[0]
    assert proposal.disposition == "saved"
    assert not proposal.actual_paths
    rendered = render_learning(reopened)
    assert f"Saved in {path}" in rendered
    assert "its current location is uncertain." in rendered
    assert "active for future runs" not in rendered
    recall = asyncio.run(
        search_memory(tmp_path, "queue cleanup complete lesson", MemorySettings())
    )
    assert all(proposal.markdown not in section.content for section in recall.selected)


@pytest.mark.parametrize("recreate_root", [False, True])
def test_renamed_append_keeps_confirmed_location(tmp_path, recreate_root):
    path, guide, _, results, saved, pending = setup_move(
        tmp_path, include_duplicate=True
    )
    renamed = path.rename(path.with_name("notes.md"))
    if recreate_root:
        path.write_bytes(b"# Project memory\n\nFresh content.\n")
    previous = renamed.read_bytes(), guide.read_bytes()

    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    recovered = publication_recovery.reconcile_append(
        pending, tmp_path, read_journal(results)
    )

    assert report.organization_status == "deferred"
    for outcome in (report, recovered):
        saved_lesson, duplicate = outcome.proposals
        assert saved_lesson.disposition == "saved"
        assert duplicate.disposition == "duplicate"
        assert saved_lesson.actual_paths == duplicate.actual_paths == (str(renamed),)
    assert (renamed.read_bytes(), guide.read_bytes()) == previous
    assert path.exists() == recreate_root

    from crewplane.artifacts.memory.permissions import Permissions

    renamed.replace(path)
    restored = capture_snapshot(tmp_path)
    assert not Permissions.read(restored).matching(restored)


@pytest.mark.parametrize(
    ("evidence", "cross_directory", "confirmed"),
    [
        ("[trace](logs/run.txt)", True, False),
        ("[trace]\n\n[trace]: logs/run.txt", True, False),
        ('<img src="plots/run.png" alt="run trace" />', True, False),
        ('<img src="/fallback.png" srcset="plots/run.png 2x">', True, False),
        ('<video><source src="runs/proof.webm"></video>', True, False),
        ('<video poster="runs/proof.png"></video>', True, False),
        (
            '<figure style="background-image:url(runs/proof.png)">Run trace</figure>',
            True,
            False,
        ),
        (
            """<figure style="background-image:image-set('runs/proof.png' 1x)">Run trace</figure>""",
            True,
            False,
        ),
        (
            "\n\n<style>.proof { background-image: url(runs/proof.png) }</style>\n\n",
            True,
            False,
        ),
        ('<video poster="?asset=proof"></video>', False, False),
        ('<video poster="runs/proof.png"></video>', False, True),
        (
            '<figure style="background-image:url(/proof.png)">Run trace</figure>',
            True,
            True,
        ),
    ],
)
def test_renamed_append_verifies_each_lessons_resolved_evidence(
    tmp_path, evidence, cross_directory, confirmed
):
    target = initialize_directory(tmp_path)
    results = tmp_path / "results"
    results.mkdir()
    baseline = capture_snapshot(tmp_path)
    pending = learning_outcome(baseline, results, "Relative")
    relative = pending.proposals[0].model_copy(
        update={"markdown": memory_bullet(f"See {evidence.rstrip()}")}
    )
    absolute = (
        learning_outcome(baseline, results, "Absolute")
        .proposals[0]
        .model_copy(update={"markdown": "- See [trace](https://example.org/run.txt)."})
    )
    pending = pending.model_copy(update={"proposals": (relative, absolute)})
    saved = asyncio.run(writer.save_lessons(baseline, pending, results))
    directory = target.parent / "topics" if cross_directory else target.parent
    directory.mkdir(exist_ok=True)
    destination = directory / "retained-notes.md"
    target.rename(destination)

    recovered = publication_recovery.reconcile_append(
        pending, tmp_path, read_journal(results)
    )
    live = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))

    for outcome in (recovered, live):
        relative, absolute = outcome.proposals
        assert outcome.counts()["saved_count"] == 2
        assert relative.current_location_unconfirmed == (not confirmed)
        assert relative.actual_paths == ((str(destination),) if confirmed else ())
        assert absolute.actual_paths == (str(destination),)


@pytest.mark.race
@pytest.mark.parametrize("shadow_binding", [False, True])
def test_edited_append_verifies_reference_bindings(tmp_path, shadow_binding):
    target = initialize_directory(tmp_path)
    results = tmp_path / "results"
    results.mkdir()
    baseline = capture_snapshot(tmp_path)
    draft = learning_outcome(baseline, results, "Relative")
    lesson = draft.proposals[0].model_copy(
        update={"markdown": memory_bullet("Read [proof].\n\n[proof]: original.log")}
    )
    duplicate = lesson.model_copy(
        update={
            "proposal_id": "f" * 64,
            "disposition": "duplicate",
            "duplicate_of": lesson.proposal_id,
            "reason": "duplicate_proposal",
        }
    )
    absolute = learning_outcome(baseline, results, "Unaffected").proposals[0]
    pending = draft.model_copy(update={"proposals": (lesson, duplicate, absolute)})
    saved = asyncio.run(writer.save_lessons(baseline, pending, results))
    assert saved.counts()["saved_count"] == 2
    before = target.read_bytes()
    proof = "edited.log" if shadow_binding else "original.log"
    updated = before.replace(
        b"- Read [proof].", f"[proof]: {proof}\n\n- Read [proof].".encode()
    )
    target.write_bytes(updated)

    live = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    recovered = publication_recovery.reconcile_append(
        pending, tmp_path, read_journal(results)
    )

    for outcome in (live, recovered):
        primary, repeated, unaffected = outcome.proposals
        assert outcome.counts()["saved_count"] == 2
        assert (
            primary.actual_paths
            == repeated.actual_paths
            == (() if shadow_binding else (str(target),))
        )
        assert primary.current_location_unconfirmed == shadow_binding
        assert unaffected.actual_paths == (str(target),)
    assert target.read_bytes() == updated


@pytest.mark.parametrize(
    "delete_topic", [False, pytest.param(True, marks=pytest.mark.race)]
)
def test_append_without_move_verifies_duplicate_topic_location(tmp_path, delete_topic):
    path = initialize_directory(tmp_path)
    topic = path.with_name("known.md")
    topic.write_bytes(b"- Keep this complete lesson about Existing cleanup.\n")
    results = tmp_path / "results"
    results.mkdir()
    snapshot = capture_snapshot(tmp_path)
    pending = learning_outcome(snapshot, results, "Queue cleanup")
    existing = learning_outcome(snapshot, results, "Existing cleanup")
    duplicate = existing.proposals[0].model_copy(
        update={"disposition": "duplicate", "actual_paths": (str(topic),)}
    )
    pending = pending.model_copy(update={"proposals": (*pending.proposals, duplicate)})
    saved = asyncio.run(writer.save_lessons(snapshot, pending, results))
    if delete_topic:
        topic.unlink()
    journal = read_journal(results)

    organized = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    recovered = publication_recovery.reconcile_append(pending, tmp_path, journal)

    assert journal.operations[0].proposals == (pending.proposals[0].proposal_id,)
    assert len(journal.operations) == 1
    expected = () if delete_topic else (str(topic),)
    for report in (organized, recovered):
        appended, duplicate = report.proposals
        assert appended.disposition == "saved"
        assert appended.actual_paths == (str(path),)
        assert duplicate.disposition == "duplicate"
        assert duplicate.actual_paths == expected


@pytest.mark.parametrize(
    "editor_removes_source_duplicate",
    [False, pytest.param(True, marks=pytest.mark.race)],
)
@pytest.mark.parametrize("invalid_topic", [False, True])
@pytest.mark.parametrize("edit_destination", [False, True])
def test_interrupted_report_recovers_move_with_a_duplicate_proposal(
    tmp_path,
    monkeypatch,
    editor_removes_source_duplicate,
    invalid_topic,
    edit_destination,
):
    path, guide, _, results, saved, pending = setup_move(
        tmp_path, include_duplicate=True
    )
    save_outcome(results, pending)
    if editor_removes_source_duplicate:
        publish = organizer.publish_operation

        def edit_after_copy(fd, snapshot, operation, data, learning_enabled):
            publish(fd, snapshot, operation, data, learning_enabled)
            if operation.stage == "copy":
                duplicate = pending.proposals[1]
                path.write_bytes(
                    path.read_bytes().replace(duplicate.markdown.encode(), b"")
                )

        monkeypatch.setattr(organizer, "publish_operation", edit_after_copy)
    organized = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    expected_status = "unconfirmed" if editor_removes_source_duplicate else "succeeded"
    assert organized.organization_status == expected_status

    if edit_destination:
        guide.write_bytes(
            guide.read_bytes().replace(
                b"Existing authored procedure.", b"Edited procedure."
            )
        )
        expected_status = "unconfirmed"
    if invalid_topic:
        path.with_name("unrelated.md").write_bytes(b"\xff")
    reopened = read_outcome(results)
    recovered = publication_recovery.reconcile_append(
        reopened, tmp_path, read_journal(results)
    )

    assert recovered.organization_status == expected_status
    saved_proposal, duplicate = recovered.proposals
    assert saved_proposal.disposition == "saved"
    expected_saved_paths = (
        (str(path), str(guide)) if editor_removes_source_duplicate else (str(guide),)
    )
    assert saved_proposal.actual_paths == expected_saved_paths
    assert saved_proposal.markdown in guide.read_text()
    assert (
        saved_proposal.markdown in path.read_text()
    ) == editor_removes_source_duplicate
    assert duplicate.disposition == "duplicate"
    assert (
        duplicate.actual_paths == organized.proposals[1].actual_paths == (str(guide),)
    )
    assert duplicate.markdown in guide.read_text()
    assert duplicate.markdown not in path.read_text()
    assert all(
        duplicate.proposal_id not in operation.proposals
        for operation in read_journal(results).operations
    )


def test_organization_does_not_copy_a_title_or_admit_an_unrelated_query(tmp_path):
    _, guide, _, results, saved, _ = setup_move(tmp_path)
    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    assert report.organization_status == "succeeded"
    assert "# Project memory" not in guide.read_text()

    recall = asyncio.run(
        search_memory(tmp_path, "reduce project memory consumption", MemorySettings())
    )
    assert not recall.selected


@pytest.mark.parametrize(
    "html",
    [
        '<img srcset="checks.png 320w">',
        '<svg><use xlink:href="checks.svg#retry"></use></svg>',
        '<object data="checks.pdf"></object>',
        '<video poster="checks.png"></video>',
        '<figure style="background-image:url(runs/proof.png)">Run trace</figure>',
        """<figure style="background-image:image-set('runs/proof.png' 1x)">Run trace</figure>""",
        "\n\n<style>.proof { background-image: url(runs/proof.png) }</style>\n\n",
        '<blockquote cite="checks.md">Retry proof</blockquote>',
        '\n\n<form method="post"><button>Open</button></form>\n\n',
        '\n\n<form action="checks.html"><button>Open checks</button></form>\n\n',
        '\n\n<form action="/default"><button formaction="checks.html">Open</button></form>\n\n',
        '\n\n<form action="/default"><input type="submit" formaction="checks.html"></form>\n\n',
    ],
)
def test_document_relative_html_defers_move(tmp_path, html):
    path, guide, inbound, results, saved, _ = setup_move(
        tmp_path,
        source_transform=lambda body: body.replace(
            "Linux only.", f"Linux only. {html}"
        ),
    )
    before = {file: file.read_bytes() for file in (path, guide, inbound)}
    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))

    assert report.organization_status == "failed"
    assert report.proposals[0].actual_paths == (str(path),)
    assert {file: file.read_bytes() for file in before} == before


def test_non_utf8_percent_encoded_path_defers_move(tmp_path):
    path, guide, inbound, results, saved, _ = setup_move(
        tmp_path,
        source_transform=lambda body: body.replace("checks/log.txt", "log%FF.txt"),
    )
    before = {file: file.read_bytes() for file in (path, guide, inbound)}

    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))

    assert report.organization_status == "failed"
    assert report.proposals[0].actual_paths == (str(path),)
    assert {file: file.read_bytes() for file in before} == before


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        (b"logs%2F2026.txt", "../logs%2F2026.txt"),
        (b"checks/", "../checks/"),
        (b"checks//log", "../checks//log"),
        (b"a&amp;b.md", "../a&b.md"),
        (b"checks/%2e/../proof.md", "../proof.md"),
        (b"checks/.%2E/proof.md", "../proof.md"),
    ],
)
def test_rebased_evidence_preserves_uri_path_boundaries(tmp_path, target, expected):
    path, guide, _, results, saved, _ = setup_move(
        tmp_path,
        source_transform=lambda body: body.replace("checks/log.txt", target.decode()),
    )

    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))

    assert report.organization_status == "succeeded"
    assert [
        child.attrGet("href")
        for token in parse_markdown(guide.read_text())
        for child in token.children or ()
        if child.type == "link_open"
    ] == [expected]
    assert b"Graceful stop" not in path.read_bytes()


def test_fenced_html_example_does_not_block_a_move(tmp_path):
    path, guide, inbound, results, saved, _ = setup_move(tmp_path)
    example = '```html\n<a href="example">Literal example</a>\n```'
    inbound.write_text(inbound.read_text() + f"\n{example}\n")
    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))

    assert report.organization_status == "succeeded"
    assert "### Graceful stop" not in path.read_text()
    assert "### Graceful stop" in guide.read_text()
    assert example in inbound.read_text()
    assert (
        "](topics/queues.md?view=docs:full%20page#graceful-stop)" in inbound.read_text()
    )


@pytest.mark.parametrize("attribute", ['id="graceful-stop"', 'name="graceful-stop"'])
def test_retained_source_anchor_keeps_incoming_links_in_place(tmp_path, attribute):
    path, guide, inbound, results, saved, _ = setup_move(tmp_path)
    path.write_bytes(
        path.read_bytes() + f"\n- Retained <a {attribute}></a> target.\n".encode()
    )
    before = {file: file.read_bytes() for file in (path, guide, inbound)}
    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))

    assert report.organization_status == "failed"
    assert {file: file.read_bytes() for file in before} == before


@pytest.mark.parametrize("collision", ["source", "destination"])
def test_repeated_heading_keeps_incoming_link_and_lesson_in_place(tmp_path, collision):
    path, guide, inbound, results, saved, _ = setup_move(tmp_path)
    duplicate = path if collision == "source" else guide
    duplicate.write_text(duplicate.read_text() + "\n# Graceful stop\n")
    before = {p: p.read_bytes() for p in (path, guide, inbound)}
    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    assert report.organization_status == "failed"
    assert before == {p: p.read_bytes() for p in before}


def test_proposal_with_nested_headings_stays_complete(tmp_path):
    path = initialize_directory(tmp_path)
    topic = path.with_name("queues.md")
    topic.write_text("# Queues\n\nExisting topic.\n")
    results = tmp_path / "results"
    results.mkdir()
    snapshot = capture_snapshot(tmp_path)
    pending = learning_outcome(snapshot, results, "Graceful stop", "Queues")
    proposal = pending.proposals[0]
    payload = memory_bullet(
        "Stop gracefully.\n\n### When busy\n\nWait for completion.\n\n### Additional condition\n\nOnly on Linux."
    )
    pending = pending.model_copy(
        update={"proposals": (proposal.model_copy(update={"markdown": payload}),)}
    )
    saved = asyncio.run(writer.save_lessons(snapshot, pending, results))
    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    assert report.organization_status == "succeeded"
    assert report.proposals[0].actual_paths == (str(topic),)
    assert payload not in path.read_text()
    assert any(
        s.markdown == payload for s in section_markdown("queues.md", topic.read_bytes())
    )


def test_filing_repairs_introductory_links_and_refreshes_only_existing_permissions(
    tmp_path,
):
    from crewplane.artifacts.memory.permissions import Permissions

    intro = b"See [stop](MEMORY.md#graceful-stop).\n\n"
    handbook = initialize_directory(tmp_path).with_name("logs.md")
    handbook.write_bytes(intro + b"- Keep logs.\n")
    results, saved = save_topic(tmp_path, "retained", "Logs", "Archive logs.")
    filed = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    assert filed.organization_status == "succeeded"
    _, destination, _, results, saved, _ = setup_move(tmp_path)
    original = handbook.read_bytes()
    before = capture_snapshot(tmp_path)
    retained = before.sections_by_path[handbook.name][-1]
    previous = Permissions.read(before).matching(before)[retained.identity]

    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))

    assert report.organization_status == "succeeded"
    assert report.permission_issue is None
    repaired = intro.replace(b"MEMORY.md", b"topics/queues.md")
    assert handbook.read_bytes() == original.replace(intro, repaired)
    assert b"### Graceful stop" in destination.read_bytes()
    after = capture_snapshot(tmp_path)
    permissions = Permissions.read(after).matching(after)
    manual, updated = after.sections_by_path[handbook.name]
    assert updated.content == retained.content
    assert updated.context_digest != retained.context_digest
    assert permissions[updated.identity].issuance_id != previous.issuance_id
    assert manual.identity not in permissions
    assert permissions[updated.identity].topic == previous.topic


@pytest.mark.parametrize("source_ref", ["MEMORY.md", "MEMORY%2Emd"])
def test_move_repairs_links_to_a_heading_with_inline_markup(tmp_path, source_ref):
    path, guide, inbound, results, saved, _ = setup_move(
        tmp_path,
        source_transform=lambda body: body.replace(
            "### Graceful stop", "### [Queue](queue.md) shutdown"
        ),
    )
    inbound.write_text(f"See [stop]({source_ref}#queue-shutdown).\n")
    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    assert report.organization_status == "succeeded"
    assert "### [Queue](../queue.md) shutdown" in guide.read_text()
    assert "### [Queue]" not in path.read_text()
    assert [
        child.attrGet("href")
        for token in parse_markdown(inbound.read_text())
        for child in token.children or ()
        if child.type == "link_open"
    ] == ["topics/queues.md#queue-shutdown"]


def test_destination_generated_suffix_is_reserved_for_existing_heading(tmp_path):
    path, guide, inbound, results, saved, _ = setup_move(
        tmp_path, source_transform=lambda body: body.replace("Graceful stop", "Queue-1")
    )
    guide.write_text(guide.read_text() + "\n## Queue\n\nA\n\n## Queue\n\nB\n")
    inbound.write_text("See [stop](MEMORY.md#queue-1).\n")
    before = {p: p.read_bytes() for p in (path, guide, inbound)}
    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    assert report.organization_status == "failed"
    assert before == {p: p.read_bytes() for p in before}


def test_manual_topic_rename_does_not_route_by_display_heading_or_generate_navigation(
    tmp_path,
):
    path, guide, _, results, saved, _ = setup_move(tmp_path)
    renamed = guide.with_name("Release [Notes] #2.md")
    guide.rename(renamed)
    before = path.read_bytes(), renamed.read_bytes()

    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))

    assert report.proposals[0].actual_paths == (str(path),)
    assert before == (path.read_bytes(), renamed.read_bytes())
    assert b"<!-- crewplane:topics -->" not in path.read_bytes()


def test_moving_many_sections_sections_source_once_per_version(tmp_path, monkeypatch):
    from crewplane.artifacts.memory import snapshot

    path, guide, _, results, saved, _ = setup_move(tmp_path)
    for index in range(40):
        save_topic(tmp_path, f"shutdown-{index}", "Queues", f"Procedure {index}.")
    root = path.read_text()
    original = snapshot.section_markdown
    source_reads = []

    def parse(name, data, budget=None):
        if name == path.name and data == root.encode():
            source_reads.append(name)
        return original(name, data, budget)

    monkeypatch.setattr(snapshot, "section_markdown", parse)
    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    assert report.organization_status == "succeeded"
    assert "Procedure 39." in guide.read_text()
    assert source_reads == [path.name]


def test_copy_before_removal_cannot_exceed_shared_preparation_budget(
    tmp_path, monkeypatch
):
    from crewplane.core.memory.sections import SectionBudget

    path, guide, inbound, results, saved, _ = setup_move(tmp_path)
    before = {p: p.read_bytes() for p in (path, guide, inbound)}
    budget = SectionBudget()
    for file in capture_snapshot(tmp_path).files:
        section_markdown(file.path, file.data, budget)
    used = SectionBudget().remaining - budget.remaining
    monkeypatch.setattr(publication_io, "SectionBudget", lambda: SectionBudget(used))

    outcome = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    assert outcome.organization_status == "failed"
    assert outcome.proposals[0].actual_paths == (str(path),)
    assert before == {p: p.read_bytes() for p in before}
    assert len(read_journal(results).operations) == 1

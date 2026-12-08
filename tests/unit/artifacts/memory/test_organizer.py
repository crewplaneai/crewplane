import asyncio
import shutil
from dataclasses import replace
from threading import Event
from unittest.mock import Mock

import pytest

from crewplane.artifacts.memory import organizer, publication_recovery, writer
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
from crewplane.core.memory.sections import (
    LESSON_END,
    LESSON_START,
    section_markdown,
)
from tests.helpers.memory import learning_outcome
from tests.helpers.platforms import requires_project_memory

pytestmark = requires_project_memory


def test_rewriting_relative_links_preserves_the_commonmark_title():
    original = 'See [runbook](checks/log.txt "Queue\noperations").\n'

    rewritten = rewrite_links(
        original, "MEMORY.md", "topics/queues.md", Mock(return_value=None)
    )

    assert rewritten == 'See [runbook](../checks/log.txt "Queue\noperations").\n'


def test_saved_topic_hint_applies_only_to_the_matching_lesson(tmp_path):
    root = initialize_directory(tmp_path)
    destination = root.with_name("thumbnails.md")
    destination.write_bytes(b"# Thumbnails\n")
    outcome = learning_outcome(
        capture_snapshot(tmp_path), tmp_path, "Expiration", "Thumbnails"
    )
    (proposal,) = outcome.proposals
    saved = proposal.model_copy(
        update={
            "disposition": "saved",
            "markdown": proposal.markdown.replace("Topic: Thumbnails", "Topic: Other"),
        }
    )
    root.write_bytes(
        b"# Project memory\n\n## Expiration\n\nExpire idle logins after twelve hours.\n\n"
        + saved.markdown.encode()
        + b"\n"
    )
    snapshot = capture_snapshot(tmp_path)
    sections = {f.path: section_markdown(f.path, f.data) for f in snapshot.files}

    move = choose_move(
        snapshot,
        outcome.model_copy(update={"proposals": (saved,)}),
        sections,
        root.name,
    )

    assert move.destination == destination.name
    assert [section.markdown for section in move.sections] == [saved.markdown]


def test_move_ignores_project_memory_title_as_parent_topic_regardless_of_case(tmp_path):
    root = initialize_directory(tmp_path)
    root.write_bytes(b"# pRoJeCt MeMoRy\n\n## Independent lesson\n\nKeep this here.\n")
    root.with_name("project-memory.md").write_bytes(b"# Existing topic\n")
    snapshot = capture_snapshot(tmp_path)
    inventory = {f.path: section_markdown(f.path, f.data) for f in snapshot.files}

    move = choose_move(
        snapshot, learning_outcome(snapshot, tmp_path), inventory, root.name
    )

    assert move is None


def test_move_skips_ambiguous_destination_and_keeps_equal_groups_in_source_order(
    tmp_path,
):
    root = initialize_directory(tmp_path)
    root.write_bytes(
        b"# Project memory\n\n## Blocked\n\n### Ambiguous lesson\n\nCheck both.\n\n"
        b"## Parent\n\n### First lesson\n\nTopic: Zeta\n\nCheck first.\n\n"
        b"### Second lesson\n\nTopic: Alpha\n\nCheck second.\n"
    )
    for path, heading in (
        ("blocked.md", "Blocked"),
        ("alternate.md", "Blocked"),
        ("parent.md", "Parent"),
        ("zeta.md", "Zeta"),
        ("alpha.md", "Alpha"),
    ):
        root.with_name(path).write_bytes(
            f"# {heading}\n\nExisting procedure.\n".encode()
        )
    snapshot = capture_snapshot(tmp_path)
    inventory = {f.path: section_markdown(f.path, f.data) for f in snapshot.files}

    move = choose_move(
        snapshot, learning_outcome(snapshot, tmp_path), inventory, root.name
    )

    assert move is not None
    assert move.destination == "zeta.md"
    assert [section.headings[-1] for section in move.sections] == ["First lesson"]


@pytest.mark.parametrize(
    ("source", "characters", "sections", "group_size", "moves"),
    [
        ("MEMORY.md", 12_000, 4, 4, False),
        ("MEMORY.md", 12_001, 4, 4, True),
        ("MEMORY.md", 1_000, 19, 4, False),
        ("MEMORY.md", 1_000, 20, 4, True),
        ("MEMORY.md", 12_001, 3, 3, False),
        ("notes.md", 28_000, 4, 4, False),
        ("notes.md", 28_001, 4, 4, True),
    ],
)
def test_new_topic_uses_character_section_and_group_thresholds(
    tmp_path, source, characters, sections, group_size, moves
):
    root = initialize_directory(tmp_path)
    lessons = "\n\n".join(
        f"## Lesson {index}\n\nRemember this."
        + ("\n\nTopic: Queues" if index < group_size else "")
        for index in range(sections)
    )
    text = f"{lessons}\n\n"
    root.with_name(source).write_bytes((text + "é" * (characters - len(text))).encode())
    snapshot = capture_snapshot(tmp_path)
    inventory = {f.path: section_markdown(f.path, f.data) for f in snapshot.files}

    move = choose_move(
        snapshot, learning_outcome(snapshot, tmp_path), inventory, root.name
    )

    assert (move is not None) is moves
    if move is not None:
        assert (move.source, move.destination) == (source, "queues.md")
        assert len(move.sections) == group_size


@pytest.mark.parametrize("repair_destination", [False, True])
def test_plan_only_reuses_destination_parse_when_final_bytes_match(
    tmp_path, repair_destination
):
    root, guide, inbound, _, saved, _ = setup_move(tmp_path)
    if repair_destination:
        guide.write_bytes(
            guide.read_bytes() + b"\nSee [stop](../MEMORY.md#graceful-stop).\n"
        )
    snapshot = capture_snapshot(tmp_path)
    inventory = {f.path: section_markdown(f.path, f.data) for f in snapshot.files}
    original_inventory = inventory.copy()
    move = choose_move(snapshot, saved, inventory, root.name)
    assert move is not None
    parsed = {}

    replacements, find_moved = plan_move(snapshot, move, inventory, parsed, root.name)

    assert inventory == original_inventory
    assert list(replacements) == [file.path for file in snapshot.files]
    assert find_moved(root.name, "graceful-stop") == move.destination
    assert b"### Graceful stop" not in replacements[move.source]
    assert b"### Graceful stop" in replacements[move.destination]
    assert b"topics/renamed.md?view=" in replacements[inbound.name]
    if repair_destination:
        assert b"[stop](renamed.md#graceful-stop)" in replacements[move.destination]
        assert parsed == {}
    else:
        assert parsed == {
            move.destination: section_markdown(
                move.destination, replacements[move.destination]
            )
        }
    assert capture_snapshot(tmp_path) == snapshot


def test_plan_validates_destination_before_removal_and_does_not_publish_failed_parse(
    tmp_path,
):
    root, _, _, _, saved, _ = setup_move(tmp_path)
    snapshot = capture_snapshot(tmp_path)
    inventory = {f.path: section_markdown(f.path, f.data) for f in snapshot.files}
    move = choose_move(snapshot, saved, inventory, root.name)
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
            root.name,
        )
    with pytest.raises(ValueError, match="Section boundaries cannot be preserved"):
        plan_move(snapshot, unremovable, inventory, parsed, root.name)
    assert parsed == {}
    assert capture_snapshot(tmp_path) == snapshot


def test_move_cannot_detach_platform_restriction_from_existing_topic(tmp_path):
    root = initialize_directory(tmp_path)
    root.unlink()
    topic = root.with_name("queues.md")
    original = (
        b"## Step 1\n\nDrain the queue.\n\n"
        b"## Step 2\n\nCall queueRestart.\n\n"
        b"## Only on Linux\n\nUse the Linux service manager.\n"
    )
    topic.write_bytes(original)
    results = tmp_path / "results"
    results.mkdir()
    snapshot = capture_snapshot(tmp_path)
    pending = learning_outcome(snapshot, results, "Only on macOS", "Queues")
    (proposal,) = pending.proposals
    proposal = proposal.model_copy(
        update={
            "markdown": '## Only on macOS\n\nSee [runbook](/ops "Operations").',
        },
    )
    pending = pending.model_copy(update={"proposals": (proposal,)})

    saved = asyncio.run(writer.save_lessons(snapshot, pending, results))
    after_append = root.read_bytes()
    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))

    assert topic.read_bytes() == original
    assert root.read_bytes() == after_append
    assert report.proposals[0].disposition == "saved"
    assert report.proposals[0].actual_paths == (str(root),)
    assert [op.stage for op in read_journal(results).operations] == ["append"]


def setup_move(root, include_duplicate=False):
    path = initialize_directory(root)
    guide = path.parent / "topics/renamed.md"
    guide.parent.mkdir()
    guide.write_text("# Queues\n\nExisting authored procedure.\n")
    path.write_text(
        "# Project memory\n\n## Platform\n\n### Graceful stop\n\n"
        "Topic: Queues\n\nLinux only. Use `items[0]` and read [proof](checks/log.txt).\n\n"
        "```md\n[example](unchanged)\n[example]: literal.md\n```\n"
    )
    if include_duplicate:
        path.write_text(
            path.read_text()
            + "\n## Existing cleanup\n\nKeep this complete lesson.\n\nTopic: Queues\n"
        )
    inbound = path.with_name("handbook.md")
    inbound.write_text("See [stop](MEMORY.md?view=docs:full%20page#graceful-stop).\n")
    results = root / "results"
    results.mkdir()
    snapshot = capture_snapshot(root)
    pending = learning_outcome(snapshot, results, "Queue cleanup", "Queues")
    if include_duplicate:
        existing = learning_outcome(snapshot, results, "Existing cleanup", "Queues")
        duplicate = existing.proposals[0].model_copy(
            update={"disposition": "duplicate", "actual_paths": (str(path),)}
        )
        pending = pending.model_copy(
            update={"proposals": (*pending.proposals, duplicate)}
        )
    saved = asyncio.run(writer.save_lessons(snapshot, pending, results))
    return path, guide, inbound, results, saved, pending


@pytest.mark.parametrize("fail_before_removal", [False, True])
def test_move_preserves_inherited_scope_code_and_links_and_recovers_actual_locations(
    tmp_path, monkeypatch, fail_before_removal
):
    path, guide, inbound, results, saved, pending = setup_move(tmp_path)
    original = organizer.publish_operation

    def publish(fd, snapshot, operation, payload, learning_enabled):
        checkpoints = read_journal(results).operations
        stages = ["append", "copy", "links", "remove"]
        assert [op.stage for op in checkpoints] == stages
        next_index = stages.index(operation.stage)
        assert [op.observed for op in checkpoints] == [
            index < next_index for index in range(len(stages))
        ]
        if fail_before_removal and operation.stage == "remove":
            raise PermissionError("blocked removal")
        original(fd, snapshot, operation, payload, learning_enabled)

    monkeypatch.setattr(organizer, "publish_operation", publish)
    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    assert report.organization_status == (
        "unconfirmed" if fail_before_removal else "succeeded"
    )
    assert "[proof](../checks/log.txt)" in guide.read_text()
    assert "[example](unchanged)" in guide.read_text()
    assert "[example]: literal.md" in guide.read_text()
    assert "`items[0]`" in guide.read_text()
    moved = next(
        s
        for s in section_markdown("topics/renamed.md", guide.read_bytes())
        if s.headings[-1] == "Graceful stop"
    )
    assert "## Platform" in moved.scope
    assert "Linux only." in moved.markdown
    assert (
        "[stop](topics/renamed.md?view=docs:full%20page#graceful-stop)"
        in inbound.read_text()
    )
    expected = {str(guide), str(path)} if fail_before_removal else {str(guide)}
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
    path, guide, inbound, results, saved, _ = setup_move(tmp_path)
    path.write_text(
        path.read_text().replace(
            "Topic: Queues", '<a name="legacy-stop"></a>\n\nTopic: Queues', 1
        )
    )
    inbound.write_text("See [stop](MEMORY.md#legacy-stop).\n")
    before = {file: file.read_bytes() for file in (path, guide, inbound)}

    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))

    assert report.organization_status == "failed"
    assert report.proposals[0].actual_paths == (str(path),)
    assert {file: file.read_bytes() for file in before} == before


def test_sole_exception_stays_with_its_inherited_instruction(tmp_path):
    path, guide, inbound, results, saved, _ = setup_move(tmp_path)
    path.write_text(
        path.read_text().replace(
            "## Platform\n\n### Graceful stop\n\n",
            "## Payment retry\n\nRetry all charges.\n\n### Exceptions\n\n"
            "Never retry without an idempotency key.\n\n",
        )
    )
    before = {file: file.read_bytes() for file in (path, guide, inbound)}

    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    recall = asyncio.run(search_memory(tmp_path, "payment retry", MemorySettings()))

    assert report.organization_status == "failed"
    assert {file: file.read_bytes() for file in before} == before
    instructions = [s for s in recall.selected if "Retry all charges." in s.content]
    assert [s.path for s in instructions] == [path.name]
    assert "Never retry without an idempotency key." in instructions[0].content


@pytest.mark.parametrize("attribute", ['ID="queue-cleanup"', "name=queue-cleanup"])
def test_destination_explicit_anchor_defers_move(tmp_path, attribute):
    path, guide, inbound, results, saved, _ = setup_move(tmp_path)
    guide.write_text(guide.read_text() + f"\nExisting <a {attribute}></a> target.\n")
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
    read = writer.read_contained_bytes
    switched_topic = b"# Queues\n\nDifferent checkout procedure.\n"

    def switch_during_readback(root, relative, limit):
        if relative.endswith("/MEMORY.md"):
            assert saved.proposals[0].markdown not in path.read_text()
            isolated_git.run_text(tmp_path, "checkout", "-b", "different")
            guide.write_bytes(switched_topic)
        return read(root, relative, limit)

    monkeypatch.setattr(writer, "read_contained_bytes", switch_during_readback)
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
    assert "topics/renamed.md?" in inbound.read_text()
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
    assert inbound.read_bytes() == b"See [stop](topics/renamed.md#graceful-stop).\n"


def test_move_repairs_incoming_link_with_literal_plus_in_topic_path(tmp_path):
    path, guide, inbound, results, saved, _ = setup_move(tmp_path)
    source = path.with_name("ops+jobs.md")
    data = path.read_bytes()
    first = data.index(b"## Platform")
    lesson = saved.proposals[0].markdown.encode()
    end = data.index(lesson)
    source.write_bytes(
        data[:first]
        + data[first:end].replace(b"Topic: Queues", b"Topic: Workers")
        + b"\n## Independent\n\n"
        + b"Unrelated details. " * 1500
    )
    guide.write_bytes(guide.read_bytes().replace(b"# Queues", b"# Workers"))
    path.write_bytes(data[:first] + data[end:])
    inbound.write_bytes(b"See [stop](ops+jobs.md#graceful-stop).\n")

    outcome = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))

    assert outcome.organization_status == "succeeded"
    assert b"### Graceful stop" in guide.read_bytes()
    assert b"### Graceful stop" not in source.read_bytes()
    assert inbound.read_bytes() == b"See [stop](topics/renamed.md#graceful-stop).\n"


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
            path.write_bytes(current.replace(lesson, b"# Production only\n\n" + lesson))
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
            b"# Production only\n\nAffected scope.\n\n" + proposal.markdown.encode(),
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
    example = "\n\n```md\n<!-- crewplane:topics -->\nexample text\n<!-- /crewplane:topics -->\n```\n"
    path.write_text(path.read_text() + "\n## Navigation syntax\n" + example)
    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    assert report.organization_status == "succeeded"
    assert example in path.read_text()


def test_navigation_regeneration_preserves_procedure_after_unicode_separators(tmp_path):
    path, guide, _, results, saved, _ = setup_move(tmp_path)
    procedure = (
        "## Retained procedure\n\nKeep this sentence.\u2028\u2028\u2028\u2028\u2028Still here.\n\n"
        + "~~~text\nStep one\nStep two\nStep three\n~~~\n"
    ).encode()
    navigation = (
        b"<!-- crewplane:topics -->\n- old navigation\n<!-- /crewplane:topics -->\n"
    )
    path.write_bytes(path.read_bytes() + b"\n" + procedure + b"\n" + navigation)

    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))

    assert report.organization_status == "succeeded"
    assert procedure in path.read_bytes()
    assert (
        f"]({guide.relative_to(path.parent).as_posix()})".encode() in path.read_bytes()
    )
    assert b"old navigation" not in path.read_bytes()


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
    assert f"Confirmed append: {path}" in rendered
    assert "Current location could not be confirmed." in rendered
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
        update={"markdown": f"## Relative\n\nSee {evidence.rstrip()}"}
    )
    absolute = (
        learning_outcome(baseline, results, "Absolute")
        .proposals[0]
        .model_copy(
            update={
                "markdown": "## Absolute\n\nSee [trace](https://example.org/run.txt)."
            }
        )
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
        update={"markdown": "## Relative\n\nRead [proof].\n\n[proof]: original.log"}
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
        b"## Relative", f"## Collected logs\n\n[proof]: {proof}\n\n## Relative".encode()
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
    topic.write_bytes(b"## Existing cleanup\n\nKeep this complete lesson.\n")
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


def test_copied_project_title_does_not_admit_unrelated_memory_query(tmp_path):
    _, guide, _, results, saved, _ = setup_move(tmp_path)
    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    assert report.organization_status == "succeeded"
    assert "# Project memory" in guide.read_text()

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
    path, guide, inbound, results, saved, _ = setup_move(tmp_path)
    path.write_text(path.read_text().replace("Linux only.", f"Linux only. {html}"))
    before = {file: file.read_bytes() for file in (path, guide, inbound)}
    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))

    assert report.organization_status == "failed"
    assert report.proposals[0].actual_paths == (str(path),)
    assert {file: file.read_bytes() for file in before} == before


def test_non_utf8_percent_encoded_path_defers_move(tmp_path):
    path, guide, inbound, results, saved, _ = setup_move(tmp_path)
    path.write_bytes(path.read_bytes().replace(b"checks/log.txt", b"log%FF.txt"))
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
    path, guide, _, results, saved, _ = setup_move(tmp_path)
    path.write_bytes(path.read_bytes().replace(b"checks/log.txt", target))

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
        "](topics/renamed.md?view=docs:full%20page#graceful-stop)"
        in inbound.read_text()
    )


@pytest.mark.parametrize("attribute", ['id="graceful-stop"', 'name="graceful-stop"'])
def test_retained_source_anchor_keeps_incoming_links_in_place(tmp_path, attribute):
    path, guide, inbound, results, saved, _ = setup_move(tmp_path)
    path.write_text(
        path.read_text().replace(
            "## Platform", f"## Retained\n\n<a {attribute}></a>\n\n## Platform"
        )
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


@pytest.mark.parametrize(
    "covering_section",
    [False, True],
    ids=["section-inside-proposal", "proposal-inside-section"],
)
def test_move_rejects_proper_overlap_before_planning(
    tmp_path, monkeypatch, covering_section
):
    path, guide, inbound, results, saved, _ = setup_move(tmp_path)
    (proposal,) = saved.proposals
    before = {file: file.read_bytes() for file in (path, guide, inbound)}
    section = next(
        section
        for section in section_markdown(path.name, before[path])
        if section.markdown == proposal.markdown
    )
    overlap = (
        f"{section.markdown}\n\nAdditional note."
        if covering_section
        else section.markdown.split("\n\n", 1)[1]
    )
    move = Move(
        path.name,
        guide.relative_to(path.parent).as_posix(),
        (section.model_copy(update={"markdown": overlap}),),
    )
    monkeypatch.setattr(organizer, "choose_move", Mock(return_value=move))
    monkeypatch.setattr(
        organizer, "plan_move", Mock(side_effect=AssertionError("Unexpected planning"))
    )

    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))

    assert report.organization_status == "failed"
    assert report.proposals[0].actual_paths == (str(path),)
    assert [op.stage for op in read_journal(results).operations] == ["append"]
    assert {file: file.read_bytes() for file in before} == before


def test_proposal_with_multiple_peer_headings_stays_complete(tmp_path):
    path = initialize_directory(tmp_path)
    topic = path.with_name("queues.md")
    topic.write_text("# Queues\n\nExisting topic.\n")
    results = tmp_path / "results"
    results.mkdir()
    snapshot = capture_snapshot(tmp_path)
    pending = learning_outcome(snapshot, results, "Graceful stop", "Queues")
    proposal = pending.proposals[0]
    head, body = proposal.markdown.split("\n\n", 1)
    payload = f"{head}\n\n{LESSON_START}\n\n{body}\n\n## Additional condition\n\nOnly on Linux.\n\n{LESSON_END}"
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


@pytest.mark.parametrize("source_ref", ["MEMORY.md", "MEMORY%2Emd"])
def test_move_repairs_links_to_a_heading_with_inline_markup(tmp_path, source_ref):
    path, guide, inbound, results, saved, _ = setup_move(tmp_path)
    path.write_text(
        path.read_text().replace("### Graceful stop", "### [Queue](queue.md) shutdown")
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
    ] == ["topics/renamed.md#queue-shutdown"]


def test_destination_generated_suffix_is_reserved_for_existing_heading(tmp_path):
    path, guide, inbound, results, saved, _ = setup_move(tmp_path)
    path.write_text(path.read_text().replace("Graceful stop", "Queue-1"))
    guide.write_text(guide.read_text() + "\n## Queue\n\nA\n\n## Queue\n\nB\n")
    inbound.write_text("See [stop](MEMORY.md#queue-1).\n")
    before = {p: p.read_bytes() for p in (path, guide, inbound)}
    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    assert report.organization_status == "failed"
    assert before == {p: p.read_bytes() for p in before}


def test_regenerated_navigation_encodes_renamed_topic_path_and_label(tmp_path):
    path, guide, _, results, saved, _ = setup_move(tmp_path)
    renamed = guide.with_name("Release [Notes] #2.md")
    guide.rename(renamed)
    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    assert report.organization_status == "succeeded"
    assert (
        r"[Release \[Notes\] #2](topics/Release%20%5BNotes%5D%20%232.md)"
        in path.read_text()
    )


def test_moving_many_sections_sections_source_once_per_version(tmp_path, monkeypatch):
    path, guide, _, results, saved, _ = setup_move(tmp_path)
    root = path.read_text() + "".join(
        f"\n## Shutdown {index}\n\nTopic: Queues\n\nProcedure {index}.\n"
        for index in range(40)
    )
    path.write_text(root)
    original = organizer.section_markdown
    source_reads = []

    def parse(name, data, budget=None):
        if name == path.name and data == root.encode():
            source_reads.append(name)
        return original(name, data, budget)

    monkeypatch.setattr(organizer, "section_markdown", parse)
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
    monkeypatch.setattr(writer, "SectionBudget", lambda: SectionBudget(used))

    outcome = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    assert outcome.organization_status == "failed"
    assert outcome.proposals[0].actual_paths == (str(path),)
    assert before == {p: p.read_bytes() for p in before}
    assert len(read_journal(results).operations) == 1

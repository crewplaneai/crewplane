"""Filing depends on exact current permissions and unique Markdown revisions."""

import asyncio
from unittest.mock import patch

import pytest

from crewplane.artifacts.memory import organizer
from crewplane.artifacts.memory.lesson_metadata import verified_section_topics
from crewplane.artifacts.memory.permissions import Permissions
from crewplane.artifacts.memory.publication_journal import (
    Operation,
    read_journal,
    write_journal,
)
from crewplane.artifacts.memory.reports import RECEIPT, save_outcome
from crewplane.artifacts.memory.snapshot import capture_snapshot
from crewplane.cli.memory.preflight import search_memory
from crewplane.cli.memory.setup_project import initialize_directory
from crewplane.core.config import MemorySettings
from crewplane.core.memory.models import digest_payload
from crewplane.core.memory.sections import section_markdown
from tests.helpers.memory_publication import save_topic
from tests.helpers.platforms import requires_project_memory

pytestmark = requires_project_memory


def current_permissions(snapshot):
    return Permissions.read(snapshot).matching(snapshot)


def observed_topics(project):
    snapshot = capture_snapshot(project)
    return verified_section_topics(snapshot, current_permissions(snapshot))


def test_equivalent_copy_queries_reuse_one_corpus_index():
    from crewplane.core.memory.lesson_matcher import LessonMatcher
    from crewplane.core.memory.models import PARTIAL_VERIFICATION

    visits = resolutions = 0

    class CountedSections(tuple):
        def __iter__(self):
            nonlocal visits
            for item in super().__iter__():
                visits += 1
                yield item

    def resolve(path):
        nonlocal resolutions
        resolutions += 1
        return path.lower()

    bullets = [f"- Check [lease {i}](Guide.md)." for i in range(32)]
    bullets.append(f"- Check [lease 0](guide.md). {PARTIAL_VERIFICATION}")
    sections = section_markdown("MEMORY.md", "\n".join(bullets).encode())
    matcher = LessonMatcher(CountedSections(sections), resolve)
    copies = (sections[0], sections[-1])
    for section in sections:
        expected = copies if section in copies else (section,)
        assert matcher.find_equivalent_copies(section) == expected
    assert visits <= 3 * len(sections)
    assert resolutions == len(sections)
    assert matcher.find_matching_advice("MEMORY.md", bullets[0]) == (sections[0],)


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "missing receipt",
        "missing observation",
        "missing topic",
        "human edit",
        "manual move",
        "duplicate occurrence",
    ],
)
def test_topic_requires_exact_permitted_unambiguous_revision(tmp_path, change):
    target = initialize_directory(tmp_path)
    results, saved = save_topic(
        tmp_path,
        "first",
        None if change == "missing topic" else "Queues",
        "For queueRestart, retain the lease.",
    )
    (proposal,) = saved.proposals
    if change == "missing receipt":
        (results / RECEIPT).unlink()
    elif change == "missing observation":
        journal = read_journal(results)
        write_journal(
            results,
            journal.model_copy(
                update={
                    "operations": tuple(
                        op.model_copy(update={"observed": False})
                        for op in journal.operations
                    ),
                }
            ),
        )
    elif change == "human edit":
        target.write_bytes(
            target.read_bytes().replace(b"retain the lease", b"retain the owner")
        )
    elif change == "manual move":
        target.rename(target.with_name("operator-notes.md"))
    elif change == "duplicate occurrence":
        target.write_bytes(
            target.read_bytes() + ("\n" + proposal.markdown + "\n").encode()
        )

    later_results, later = save_topic(
        tmp_path, "trigger", None, "Check watchdog status."
    )
    topics = observed_topics(tmp_path)

    assert topics == (
        {(target.name, digest_payload(proposal.markdown)): "Queues"}
        if change in {"none", "missing receipt", "missing observation"}
        else {}
    )
    recall = asyncio.run(search_memory(tmp_path, "queueRestart", MemorySettings()))
    assert len(recall.selected) == 1
    assert "For queueRestart, retain the" in recall.selected[0].markdown


def test_conflicting_receipt_topic_cannot_supply_a_filing_label(tmp_path):
    initialize_directory(tmp_path)
    results, saved = save_topic(
        tmp_path, "first", "Queues", "For queueRestart, retain the lease."
    )
    conflicting = saved.proposals[0].model_copy(update={"topic": "Replicas"})
    save_outcome(results, saved.model_copy(update={"proposals": (conflicting,)}))

    assert list(observed_topics(tmp_path).values()) == ["Queues"]


def test_historical_copy_record_cannot_override_current_topic(tmp_path):
    target = initialize_directory(tmp_path)
    results, saved = save_topic(
        tmp_path, "first", "Queues", "For queueRestart, retain the lease."
    )
    journal = read_journal(results)
    known = journal.operations[0]
    (digest,) = known.section_digests.values()
    unknown_copy = Operation(
        path=target.name,
        before=known.after,
        after=known.after,
        proposals=(),
        observed=True,
        stage="copy",
        copied_lessons={"a" * 64: digest},
    )
    write_journal(
        results,
        journal.model_copy(update={"operations": (*journal.operations, unknown_copy)}),
    )

    assert list(observed_topics(tmp_path).values()) == ["Queues"]


@pytest.mark.parametrize("later_move", [False, True])
@pytest.mark.parametrize("interruption", ["record_copy", "remove"])
def test_unfinished_copy_has_no_unique_filing_or_update_location(
    tmp_path, monkeypatch, later_move, interruption
):
    target = initialize_directory(tmp_path)
    destination = target.parent / "topics/queues.md"
    destination.parent.mkdir()
    destination.write_bytes(b"- Existing guidance.\n")
    results, saved = save_topic(
        tmp_path, "first", "Queues", "For queueRestart, retain the [lease](lease.md)."
    )
    if later_move:
        results, saved = save_topic(tmp_path, "later", None, "Check watchdog status.")
    publish = organizer.publish_operation

    def block_remove(fd, snapshot, operation, data, learning_enabled):
        if operation.stage == "remove":
            raise PermissionError("Interrupted after verified copy.")
        publish(fd, snapshot, operation, data, learning_enabled)

    def block_copy_observation(directory, journal):
        if any(op.stage == "copy" and op.observed for op in journal.operations):
            raise OSError("Could not record the copy.")
        write_journal(directory, journal)

    if interruption == "record_copy":
        monkeypatch.setattr(organizer, "write_journal", block_copy_observation)
    else:
        monkeypatch.setattr(organizer, "publish_operation", block_remove)
    result = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))

    assert result.organization_status == "unconfirmed"
    if not later_move:
        assert len(result.proposals[0].actual_paths) == 2
    assert b"[lease](lease.md)" in target.read_bytes()
    assert b"[lease](../lease.md)" in destination.read_bytes()
    save_outcome(results, result)
    assert not observed_topics(tmp_path)
    snapshot = capture_snapshot(tmp_path)
    copies = [
        section.identity
        for file in snapshot.files
        for section in section_markdown(file.path, file.data)
        if "queueRestart" in section.markdown
    ]
    assert len(copies) == 2
    assert current_permissions(snapshot).keys().isdisjoint(copies)
    if later_move:
        (results / RECEIPT).unlink()
        assert current_permissions(snapshot).keys().isdisjoint(copies)
    recall = asyncio.run(search_memory(tmp_path, "queueRestart", MemorySettings()))
    assert len(recall.selected) == 1
    destination.unlink()
    results, _ = save_topic(tmp_path, "subsequent", None, "Review the worker log.")
    assert not observed_topics(tmp_path)
    assert current_permissions(capture_snapshot(tmp_path)).keys().isdisjoint(copies)


def test_failed_copy_does_not_restore_source_permission(tmp_path):
    root = initialize_directory(tmp_path)
    destination = root.with_name("queues.md")
    destination.write_bytes(b"- Existing guidance.\n")
    results, saved = save_topic(tmp_path, "first", "Queues", "Retain the lease.")

    with patch.object(organizer, "publish_operation", side_effect=PermissionError):
        interrupted = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    save_outcome(results, interrupted)
    assert interrupted.organization_status == "unconfirmed"
    assert destination.read_bytes() == b"- Existing guidance.\n"

    results, later = save_topic(tmp_path, "later", None, "Check watchdog status.")
    moved = asyncio.run(organizer.organize_lessons(tmp_path, results, later))
    save_outcome(results, moved)
    assert moved.organization_status == "not_needed"
    assert b"Retain the lease." in root.read_bytes()
    assert destination.read_bytes() == b"- Existing guidance.\n"
    assert not observed_topics(tmp_path)


@pytest.mark.parametrize("edited", [False, True], ids=["verified-group", "human-edit"])
def test_four_distinct_confirmed_runs_fill_only_a_qualified_topic_group(
    tmp_path, edited
):
    target = initialize_directory(tmp_path)
    target.write_bytes(
        target.read_bytes()
        + b"".join(f"- Manual lesson {i}.\n".encode() for i in range(15))
    )
    for i in range(4):
        results, saved = save_topic(
            tmp_path,
            f"queue-{i}",
            "Queues",
            f"For queueFlag_{i}, retain the lease.\n  Unless a backup is in progress.",
        )
    no_move = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    destination = target.with_name("queues.md")

    assert not destination.exists()
    assert no_move.proposals[0].actual_paths == (str(target),)
    assert len(section_markdown(target.name, target.read_bytes())) == 19

    if edited:
        target.write_bytes(
            target.read_bytes().replace(
                b"For queueFlag_0, retain the lease.",
                b"For queueFlag_0, retain the owner.",
            )
        )
    target.write_bytes(target.read_bytes() + b"\n- One more manual lesson.\n")
    moved = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))

    assert destination.exists() == (not edited)
    assert moved.proposals[0].actual_paths == (str(target if edited else destination),)
    if not edited:
        assert moved.organization_status == "succeeded"
        assert len(section_markdown(destination.name, destination.read_bytes())) == 4
        assert b"queueFlag" not in target.read_bytes()
        assert all(
            path == destination.name and topic == "Queues"
            for (path, _), topic in observed_topics(tmp_path).items()
        )
        assert len(observed_topics(tmp_path)) == 4
    recall = asyncio.run(
        search_memory(tmp_path, "queueFlag_0", MemorySettings(max_records=1))
    )
    (section,) = recall.selected
    assert section.path == (target.name if edited else destination.name)
    assert "Unless a backup is in progress." in section.markdown


def test_recreated_topic_retires_ownership_of_manually_restored_bullets(tmp_path):
    root = initialize_directory(tmp_path)
    topic = root.with_name("queues.md")
    topic.write_bytes(b"# Queues\n")
    results, saved = save_topic(tmp_path, "old", "Queues", "Keep the queue lease.")
    moved = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    save_outcome(results, moved)
    assert moved.proposals[0].actual_paths == (str(topic),)
    topic.unlink()

    root.write_bytes(
        root.read_bytes()
        + b"".join(f"- Manual lesson {i}.\n".encode() for i in range(16))
    )
    for i in range(4):
        results, saved = save_topic(
            tmp_path, f"new-{i}", "Queues", f"Check queue {i} before deployment."
        )
    moved = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    save_outcome(results, moved)
    topic.write_bytes(topic.read_bytes() + b"\n- Keep the queue lease.\n")

    owners = current_permissions(capture_snapshot(tmp_path))
    sections = capture_snapshot(tmp_path).sections_by_path[topic.name]
    assert len(owners) == 4
    assert owners.keys() == {
        s.identity for s in sections if "Check queue" in s.markdown
    }


@pytest.mark.parametrize("next_topic", ["C#", "c#", "C++"])
def test_existing_destination_rejects_conflicting_verified_topic_from_a_prior_move(
    tmp_path, next_topic
):
    root = initialize_directory(tmp_path)
    destination = root.with_name("c.md")
    destination.write_bytes(b"- Manual shared reference.\n")
    first_results, first = save_topic(
        tmp_path, "sharp", "C#", "For sharpLease, retain the lease."
    )
    moved = asyncio.run(organizer.organize_lessons(tmp_path, first_results, first))
    assert moved.organization_status == "succeeded"
    assert moved.proposals[0].actual_paths == (str(destination),)
    save_outcome(first_results, moved)
    before = destination.read_bytes()
    results, saved = save_topic(
        tmp_path, "later", next_topic, "For nextLease, verify the owner."
    )

    organized = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))

    conflicting = next_topic == "C++"
    assert organized.proposals[0].actual_paths == (
        str(root if conflicting else destination),
    )
    assert (destination.read_bytes() == before) is conflicting
    assert (b"nextLease" in root.read_bytes()) is conflicting
    assert b"sharpLease" in destination.read_bytes()
    assert (
        observed_topics(tmp_path)[
            (
                (root if conflicting else destination).name,
                digest_payload(saved.proposals[0].markdown),
            )
        ]
        == next_topic
    )

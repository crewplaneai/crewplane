import asyncio
import errno
import hashlib
from contextlib import contextmanager
from threading import Event
from unittest.mock import Mock

import pytest

from crewplane.artifacts.memory import lesson_append, publication_io, writer
from crewplane.artifacts.memory.publication_journal import read_journal
from crewplane.artifacts.memory.snapshot import capture_snapshot
from crewplane.cli.memory.setup_project import initialize_directory
from crewplane.core.memory.markdown import reference_bindings
from crewplane.core.memory.models import digest_payload
from crewplane.core.memory.packets import PacketContents
from crewplane.core.memory.proposal_batch_classifier import classify_candidates
from crewplane.core.memory.sections import section_markdown
from tests.helpers import isolated_git as git_support
from tests.helpers.memory import (
    compatible_lesson,
    evidence_receipt,
    learning_outcome,
    lesson_document,
    memory_bullet,
)
from tests.helpers.platforms import requires_project_memory

isolated_git = git_support.isolated_git

pytestmark = requires_project_memory


@pytest.mark.parametrize(
    "original",
    [
        b"# Legacy v1\n\nFor version 1 only.\n",
        b"# Project memory\n\n```markdown\nunclosed example\n",
    ],
)
def test_unsafe_append_leaves_the_complete_lesson_for_manual_application(
    tmp_path, original
):
    target = initialize_directory(tmp_path)
    target.write_bytes(original)
    results = tmp_path / "results"
    results.mkdir()
    snapshot = capture_snapshot(tmp_path)
    pending = learning_outcome(snapshot, results)
    outcome = asyncio.run(writer.save_lessons(snapshot, pending, results))
    proposal = outcome.proposals[0]
    assert proposal.disposition == "unsaved"
    assert proposal.reason == "unsafe_markdown_append"
    assert proposal.markdown == pending.proposals[0].markdown
    assert target.read_bytes() == original
    assert not (results / "memory-write.json").exists()


def test_append_cannot_detach_an_existing_platform_restriction(tmp_path):
    target = initialize_directory(tmp_path)
    original = (
        b"# Project memory\n\n"
        b"## Restart\n\nCall queueRestart.\n\n"
        b"## Only on Linux\n\nVerify the Linux queue lease.\n"
    )
    target.write_bytes(original)
    baseline = capture_snapshot(tmp_path)
    results = tmp_path / "result"
    results.mkdir()
    pending = learning_outcome(baseline, results)
    proposal = pending.proposals[0].model_copy(
        update={
            "title": "Only on macOS",
            "markdown": "- Use the macOS queue service.",
        }
    )
    pending = pending.model_copy(update={"proposals": (proposal,)})
    assert not section_markdown(target.name, original)

    (reported,) = asyncio.run(writer.save_lessons(baseline, pending, results)).proposals

    assert reported.disposition == "unsaved"
    assert reported.reason == "unsafe_markdown_append"
    assert reported.markdown == proposal.markdown
    assert reported.intended_path == str(target)
    assert target.read_bytes() == original
    assert not (results / "memory-write.json").exists()


@pytest.mark.parametrize("mixed_batch", [False, True])
@pytest.mark.parametrize(
    "old_reference, new_reference, saved",
    [
        ("[proof]: old.log", "See [proof].\n\n[proof]: new.log", False),
        ("", "See [proof].\n\n[proof]: new.log", False),
        ("[proof]: old.log", "See [proof].\n\n[proof]: old.log", True),
    ],
    ids=["shadowed-proposal", "new-binding-in-old-lesson", "same-binding"],
)
def test_append_preserves_file_local_reference_bindings(
    tmp_path, old_reference, new_reference, saved, mixed_batch
):
    target = initialize_directory(tmp_path)
    original = f"# Project memory\n\n- Archive [proof].\n\n{old_reference}\n"
    target.write_bytes(original.encode())
    baseline = capture_snapshot(tmp_path)
    results = tmp_path / "result"
    results.mkdir()
    pending = learning_outcome(baseline, results)
    proposal = pending.proposals[0].model_copy(
        update={"markdown": memory_bullet(new_reference)}
    )
    compatible = proposal.model_copy(
        update={
            "proposal_id": digest_payload({"lesson": "independent"}),
            "title": "Rollback",
            "markdown": "- Call queueRollback.",
        }
    )
    proposals = (proposal, compatible) if mixed_batch else (proposal,)
    pending = pending.model_copy(update={"proposals": proposals})

    reported, *others = asyncio.run(
        writer.save_lessons(baseline, pending, results)
    ).proposals

    assert (reported.disposition == "saved") == saved
    if mixed_batch:
        (independent,) = others
        assert independent.disposition == "saved"
        assert independent.markdown in target.read_text()
        assert target.read_bytes().startswith(original.encode())
        journal = read_journal(results)
        assert journal.incomplete_proposals == (
            () if saved else (proposal.proposal_id,)
        )
        assert journal.operations[0].proposals == (
            (proposal.proposal_id, independent.proposal_id)
            if saved
            else (independent.proposal_id,)
        )
    if saved:
        assert reported.markdown in target.read_text()
    else:
        assert reported.reason == "unsafe_markdown_append"
        assert reported.markdown == proposal.markdown
        assert reported.intended_path == str(target)
        assert reported.markdown not in target.read_text()
        if not mixed_batch:
            assert target.read_bytes() == original.encode()
            assert not (results / "memory-write.json").exists()


@pytest.mark.parametrize("earlier_reference", ["[proof]: first.log", ""])
def test_append_isolates_reference_collisions_between_new_lessons(
    tmp_path, earlier_reference
):
    target = initialize_directory(tmp_path)
    original = target.read_bytes()
    results = tmp_path / "result"
    results.mkdir()
    baseline = capture_snapshot(tmp_path)
    pending = learning_outcome(baseline, results)
    template = pending.proposals[0]
    proposals = tuple(
        template.model_copy(
            update={
                "proposal_id": digest_payload({"lesson": title}),
                "title": title,
                "markdown": memory_bullet(body),
            }
        )
        for title, body in (
            ("Restart", f"See [proof].\n\n{earlier_reference}".rstrip()),
            ("Verify", "Read [proof].\n\n[proof]: second.log"),
            ("Rollback", "Call queueRollback."),
        )
    )
    pending = pending.model_copy(update={"proposals": proposals})

    first, collision, independent = asyncio.run(
        writer.save_lessons(baseline, pending, results)
    ).proposals

    assert (first.disposition, collision.disposition, independent.disposition) == (
        "saved",
        "unsaved",
        "saved",
    )
    assert collision.reason == "unsafe_markdown_append"
    assert collision.markdown == proposals[1].markdown
    assert collision.intended_path == str(target)
    assert target.read_bytes() == (
        original.rstrip(b"\n")
        + f"\n\n{first.markdown}\n\n{independent.markdown}\n".encode()
    )
    journal = read_journal(results)
    assert journal.incomplete_proposals == (collision.proposal_id,)
    assert journal.operations[0].proposals == (
        first.proposal_id,
        independent.proposal_id,
    )


@pytest.mark.parametrize("bad_first", [True, False])
@pytest.mark.parametrize(
    "unsafe_lesson",
    [
        "## Exceptions for all procedures\n\nUse staging only.",
        "- Call queueRestart and run the following two checks.",
        "- Call queueRestart and run the following two checks.\n\n"
        "  ### Check 1\n\n  Verify the lease.",
    ],
)
def test_append_isolates_an_unsafe_proposal_from_an_independent_save(
    tmp_path, bad_first, unsafe_lesson
):
    target = initialize_directory(tmp_path)
    original = b"# Project memory\n\n- Record the queue depth.\n"
    target.write_bytes(original)
    results = tmp_path / "result"
    results.mkdir()
    baseline = capture_snapshot(tmp_path)
    pending = learning_outcome(baseline, results)
    unsafe = pending.proposals[0].model_copy(update={"markdown": unsafe_lesson})
    rollback = unsafe.model_copy(
        update={
            "proposal_id": digest_payload({"lesson": "independent"}),
            "markdown": "- Call queueRollback.",
        }
    )
    proposals = (unsafe, rollback) if bad_first else (rollback, unsafe)
    pending = pending.model_copy(update={"proposals": proposals})

    outcome = asyncio.run(writer.save_lessons(baseline, pending, results))

    rejected, saved = outcome.proposals if bad_first else reversed(outcome.proposals)
    assert rejected.disposition == "unsaved"
    assert rejected.reason == "unsafe_markdown_append"
    assert rejected.markdown == unsafe_lesson
    assert rejected.intended_path == str(target)
    assert saved.disposition == "saved"
    assert target.read_bytes() == original + f"\n{rollback.markdown}\n".encode()
    journal = read_journal(results)
    assert journal.incomplete_proposals == (unsafe.proposal_id,)
    assert journal.operations[0].proposals == (rollback.proposal_id,)


@pytest.mark.parametrize("large_first", [False, True])
@pytest.mark.parametrize("limit", ["bytes", "expanded"])
def test_append_screens_each_proposal_against_unchanged_topics(
    tmp_path, monkeypatch, large_first, limit
):
    target = initialize_directory(tmp_path)
    original = b"# Project memory\n\n- Record queue depth.\n"
    target.write_bytes(original)
    topic = target.with_name("queue.md")
    topic_data = b"# Operations\n\n- " + b"Escalate. " * 400
    topic.write_bytes(topic_data)
    baseline = capture_snapshot(tmp_path)
    results = tmp_path / "results"
    results.mkdir()
    pending = learning_outcome(baseline, results)
    oversized = pending.proposals[0].model_copy(
        update={"markdown": "- " + "Required details. " * 150}
    )
    small = oversized.model_copy(
        update={
            "proposal_id": digest_payload({"lesson": "rollback"}),
            "markdown": "- Call queueRollback.",
        }
    )
    if limit == "bytes":
        for module in (publication_io, lesson_append):
            monkeypatch.setattr(
                module, "SOURCE_LIMIT", len(original) + len(topic_data) + 1024
            )
    else:
        from crewplane.core.memory.sections import SectionBudget

        budget = SectionBudget()
        section_markdown(target.name, original, budget)
        section_markdown(topic.name, topic_data, budget)
        used = SectionBudget().remaining - budget.remaining
        for module in (publication_io, lesson_append):
            monkeypatch.setattr(
                module, "SectionBudget", lambda: SectionBudget(used + 1024)
            )
    pending = pending.model_copy(
        update={"proposals": (oversized, small) if large_first else (small, oversized)}
    )

    outcome = asyncio.run(writer.save_lessons(baseline, pending, results))

    rejected, saved = outcome.proposals if large_first else reversed(outcome.proposals)
    assert rejected.disposition == "unsaved"
    assert rejected.reason == "capacity_limit"
    assert rejected.markdown == oversized.markdown
    assert rejected.intended_path == str(target)
    assert saved.disposition == "saved"
    assert target.read_bytes() == original + f"\n{small.markdown}\n".encode()
    assert topic.read_bytes() == topic_data
    journal = read_journal(results)
    assert journal.capacity_proposals == (oversized.proposal_id,)
    assert journal.operations[0].proposals == (small.proposal_id,)


def test_append_accepts_an_ordinary_ordered_list_for_counted_checks(tmp_path):
    target = initialize_directory(tmp_path)
    baseline = capture_snapshot(tmp_path)
    results = tmp_path / "results"
    results.mkdir()
    pending = learning_outcome(baseline, results)
    markdown = (
        "- Run the following two checks before restarting.\n\n"
        "  1. Verify the lease.\n  2. Confirm the queue is empty."
    )
    proposal = pending.proposals[0].model_copy(update={"markdown": markdown})

    outcome = asyncio.run(
        writer.save_lessons(
            baseline, pending.model_copy(update={"proposals": (proposal,)}), results
        )
    )

    assert outcome.proposals[0].disposition == "saved"
    assert markdown.encode() in target.read_bytes()


@pytest.mark.parametrize("same_binding", [False, True])
@pytest.mark.parametrize(
    "prefix",
    ["", "[unbound]: " + "x" * 2_100 + " invalid suffix\n\n"],
    ids=["short", "shortened"],
)
def test_evidence_definitions_distinguish_otherwise_identical_proposals(
    tmp_path, same_binding, prefix
):
    target = initialize_directory(tmp_path)
    results = tmp_path / "results"
    results.mkdir()
    baseline = capture_snapshot(tmp_path)
    draft = learning_outcome(baseline, results)
    first = evidence_receipt(prefix + "[proof]: a.log")
    second = evidence_receipt(
        prefix + ("[proof]: a.log" if same_binding else "[proof]: b.log")
    )
    second = second.model_copy(update={"evidence_id": "e-second"})
    packet = PacketContents(
        parent_run_id=first.run_id,
        parent_run_key="run",
        workflow_signature=draft.identity.workflow_signature,
        parent_outcome="succeeded",
        qualifications=(),
        evidence=(first, second),
        captured_at=first.captured_at,
        nodes=(),
    ).seal()
    candidate = compatible_lesson(
        title="Verification",
        body="Read [proof]. Leave [unbound] literal.",
        evidence_ids=(first.evidence_id,),
    )
    repeated = candidate.model_copy(
        update={"title": "`Verification`", "evidence_ids": (second.evidence_id,)}
    )
    proposals = classify_candidates(
        lesson_document(candidate, repeated), packet, (), target, draft.identity
    )
    saved = asyncio.run(
        writer.save_lessons(
            baseline, draft.model_copy(update={"proposals": proposals}), results
        )
    )
    (reclassified,) = classify_candidates(
        lesson_document(repeated),
        packet,
        section_markdown(target.name, target.read_bytes()),
        target,
        draft.identity,
    )

    primary, proposed = saved.proposals
    assert primary.disposition == "saved"
    assert all(
        label != "UNBOUND" for _, label, _, _ in reference_bindings(primary.markdown)
    )
    if same_binding:
        assert proposed.disposition == reclassified.disposition == "duplicate"
        assert proposed.actual_paths == reclassified.actual_paths == (str(target),)
    else:
        assert proposed.disposition == "unsaved"  # File-level binding collision.
        assert reclassified.disposition == "pending"  # Not a semantic contradiction.
        assert proposed.reason == "unsafe_markdown_append"
        assert reclassified.reason == ""
        assert proposed.actual_paths == reclassified.actual_paths == ()
        assert ("PROOF", "../execution-stages/run/node/b.log", "") in [
            binding[1:] for binding in reference_bindings(proposed.markdown)
        ]
        assert saved.counts()["manual_action_count"] == 1


@pytest.mark.parametrize(
    "change", ["edit", "add", "delete", "rename", "remove-directory", "branch"]
)
def test_writer_rechecks_complete_baseline_and_leaves_intervening_content(
    tmp_path, isolated_git, change
):
    target = initialize_directory(tmp_path)
    sibling = target.with_name("user.md")
    sibling.write_text("An existing lesson.")
    isolated_git.run_text(tmp_path, "init")
    isolated_git.run_text(tmp_path, "add", "-f", ".crewplane/memory")
    isolated_git.run_text(
        tmp_path,
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-m",
        "initial",
    )
    baseline = capture_snapshot(tmp_path)
    result = tmp_path / "result"
    result.mkdir()
    if change == "edit":
        sibling.write_text("A human edit.")
    elif change == "add":
        sibling.with_name("new.md").write_text("New authored file.")
    elif change == "delete":
        sibling.unlink()
    elif change == "rename":
        sibling.rename(sibling.with_name("renamed.md"))
    elif change == "branch":
        isolated_git.run_text(tmp_path, "checkout", "-b", "other")
    else:
        sibling.unlink()
        target.unlink()
        target.parent.rmdir()
    before = {p.name: p.read_bytes() for p in target.parent.glob("*.md")}
    report = asyncio.run(
        writer.save_lessons(baseline, learning_outcome(baseline, result), result)
    )
    assert report.proposals[0].disposition == "unsaved"
    assert report.proposals[0].reason == "source_changed"
    assert before == {p.name: p.read_bytes() for p in target.parent.glob("*.md")}
    assert target.parent.exists() == (change != "remove-directory")


@pytest.mark.race
def test_cancellation_drains_publication_before_releasing_writer_lock(
    tmp_path, monkeypatch
):
    from crewplane.artifacts.memory.locking import memory_lock

    target = initialize_directory(tmp_path)
    snapshot = capture_snapshot(tmp_path)
    results = tmp_path / "result"
    results.mkdir()
    entered, release = Event(), Event()
    publish = writer.publish_operation

    def blocked(*args):
        entered.set()
        assert release.wait(10)
        publish(*args)

    monkeypatch.setattr(writer, "publish_operation", blocked)

    async def scenario():
        task = asyncio.create_task(
            writer.save_lessons(snapshot, learning_outcome(snapshot, results), results)
        )
        try:
            assert await asyncio.to_thread(entered.wait, 10)
            task.cancel()
            with pytest.raises(TimeoutError):
                async with memory_lock(
                    target.with_name(".writer.lock"), timeout_seconds=0
                ):
                    pytest.fail("Publication was still in progress")
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert "- Keep this complete lesson about Lesson." in target.read_text()


@pytest.mark.parametrize(
    "after", [False, True], ids=["before-publication", "after-publication"]
)
def test_write_error_reconciles_observed_destination(tmp_path, monkeypatch, after):
    target = initialize_directory(tmp_path)
    snapshot = capture_snapshot(tmp_path)
    results = tmp_path / "result"
    results.mkdir()
    pending = learning_outcome(snapshot, results)
    publish = publication_io.guarded_write_bytes

    def fault(fd, name, payload, replace, guard):
        if after:
            publish(fd, name, payload, replace, guard)
        raise PermissionError("injected")

    monkeypatch.setattr(publication_io, "guarded_write_bytes", fault)
    report = asyncio.run(writer.save_lessons(snapshot, pending, results))
    assert report.counts()["saved_count"] == int(after)
    assert (pending.proposals[0].markdown in target.read_text()) == after
    assert report.proposals[0].reason == (
        "published_fingerprint_confirmed" if after else "permission_denied"
    )


@pytest.mark.parametrize(
    ("boundary", "error_code", "reason"),
    [
        ("writer_lock", errno.ENOSPC, "storage_full"),
        ("write_journal", errno.ENOSPC, "storage_full"),
        ("writer_lock", errno.EIO, "publication_failed"),
        ("write_journal", errno.EIO, "journal_write_failed"),
    ],
)
def test_failure_before_publication_preserves_pending_lesson(
    tmp_path, monkeypatch, boundary, error_code, reason
):
    target = initialize_directory(tmp_path)
    before = target.read_bytes()
    snapshot = capture_snapshot(tmp_path)
    results = tmp_path / "result"
    results.mkdir()
    pending = learning_outcome(snapshot, results)

    error = OSError(error_code, "injected failure")
    monkeypatch.setattr(writer, boundary, Mock(side_effect=error))
    (reported,) = asyncio.run(writer.save_lessons(snapshot, pending, results)).proposals

    assert (reported.disposition, reported.reason) == ("unsaved", reason)
    assert reported.markdown == pending.proposals[0].markdown
    assert target.read_bytes() == before
    assert not (results / "memory-write.json").exists()


@pytest.mark.parametrize("observe", [False, True], ids=["prepare", "observe"])
def test_append_journal_failure_reports_only_confirmed_writes(
    tmp_path, monkeypatch, observe
):
    target = initialize_directory(tmp_path)
    before = target.read_bytes()
    snapshot = capture_snapshot(tmp_path)
    results = tmp_path / "result"
    results.mkdir()
    pending = learning_outcome(snapshot, results)
    (proposal,) = pending.proposals
    write_journal = writer.write_journal

    def fail_journal(result_dir, journal):
        if journal.operations[0].observed == observe:
            raise PermissionError("journal unavailable")
        write_journal(result_dir, journal)

    monkeypatch.setattr(writer, "write_journal", fail_journal)
    (reported,) = asyncio.run(writer.save_lessons(snapshot, pending, results)).proposals

    if observe:
        (operation,) = read_journal(results).operations
        assert not operation.observed
        assert operation.after == hashlib.sha256(target.read_bytes()).hexdigest()
        assert reported.disposition == "saved"
        assert reported.reason == "readback_confirmed_journal_update_failed"
        assert reported.actual_paths == (str(target),)
        assert proposal.markdown.encode() in target.read_bytes()
    else:
        assert target.read_bytes() == before
        assert not (results / "memory-write.json").exists()
        assert reported.disposition == "unsaved"
        assert reported.reason == "permission_denied"
        assert reported.actual_paths == ()
        assert reported.markdown == proposal.markdown


@pytest.mark.parametrize("cause", ["capacity_limit", "lock_timeout"])
def test_capacity_and_lock_failures_keep_manual_payload_without_publication(
    tmp_path, monkeypatch, cause
):
    from crewplane.artifacts.memory.locking import memory_lock

    target = initialize_directory(tmp_path)
    results = tmp_path / "result"
    results.mkdir()
    snapshot = capture_snapshot(tmp_path)
    pending = learning_outcome(snapshot, results)
    before = target.read_bytes()

    async def attempt():
        if cause == "capacity_limit":
            monkeypatch.setattr(publication_io, "SOURCE_LIMIT", len(before))
            return await writer.save_lessons(snapshot, pending, results)
        lock = target.with_name(".writer.lock")
        lock.touch()
        async with memory_lock(lock):
            monkeypatch.setattr(
                publication_io,
                "memory_lock",
                lambda path: memory_lock(path, timeout_seconds=0),
            )
            return await writer.save_lessons(snapshot, pending, results)

    reported = asyncio.run(attempt())
    assert target.read_bytes() == before
    assert reported.counts()["unsaved_count"] == 1
    assert reported.proposals[0].reason == cause
    assert reported.proposals[0].markdown == pending.proposals[0].markdown
    assert reported.proposals[0].intended_path == str(target)


def test_append_rejects_combined_expanded_sections_over_budget(tmp_path, monkeypatch):
    from crewplane.core.memory.sections import SectionBudget, section_markdown

    target = initialize_directory(tmp_path)
    topic = target.with_name("large-topic.md")
    topic.write_bytes(
        b"# Operations\n\n"
        + b"- "
        + b"x" * 2048
        + b"\n\n"
        + b"- A procedure.\n\n- Another procedure.\n"
    )
    baseline = capture_snapshot(tmp_path)
    results = tmp_path / "result"
    results.mkdir()
    pending = learning_outcome(baseline, results)
    before = target.read_bytes()
    topic_budget = SectionBudget()
    section_markdown(topic.name, topic.read_bytes(), topic_budget)
    used = SectionBudget().remaining - topic_budget.remaining
    monkeypatch.setattr(publication_io, "SectionBudget", lambda: SectionBudget(used))
    outcome = asyncio.run(writer.save_lessons(baseline, pending, results))
    assert outcome.proposals[0].reason == "capacity_limit"
    assert outcome.proposals[0].markdown == pending.proposals[0].markdown
    assert target.read_bytes() == before
    assert not (results / "memory-write.json").exists()


@pytest.mark.race
def test_deletion_between_lazy_lock_creation_and_acquisition_stays_deleted(
    tmp_path, monkeypatch
):
    target = initialize_directory(tmp_path)
    baseline = capture_snapshot(tmp_path)
    results = tmp_path / "result"
    results.mkdir()
    acquire = publication_io.memory_lock

    def remove_before_lock(path):
        target.unlink()
        path.unlink()
        target.parent.rmdir()
        return acquire(path)

    monkeypatch.setattr(publication_io, "memory_lock", remove_before_lock)
    outcome = asyncio.run(
        writer.save_lessons(baseline, learning_outcome(baseline, results), results)
    )
    assert not target.parent.exists()
    assert outcome.proposals[0].disposition == "unsaved"
    assert outcome.proposals[0].reason == "source_changed"


def test_writer_does_not_lend_directory_if_locked_recheck_sees_different_identity(
    tmp_path, monkeypatch
):
    target = initialize_directory(tmp_path)
    baseline = capture_snapshot(tmp_path)
    other_project = tmp_path / "other"
    other_project.mkdir()
    initialize_directory(other_project)
    memory_directory = publication_io.memory_directory
    observations = iter((tmp_path, other_project))

    @contextmanager
    def observe_directory(project_root):
        assert project_root == tmp_path
        with memory_directory(next(observations)) as fd:
            yield fd

    monkeypatch.setattr(publication_io, "memory_directory", observe_directory)

    async def scenario():
        with pytest.raises(writer.SourceChanged, match="writer directory or lock"):
            async with writer.writer_lock(baseline):
                pytest.fail("The mismatched writer must not lend a descriptor")
        async with publication_io.memory_lock(
            target.with_name(".writer.lock"), timeout_seconds=0
        ):
            pass

    asyncio.run(scenario())


def test_final_counts_partition_duplicate_conflicting_and_uncertain_proposals(tmp_path):
    initialize_directory(tmp_path)
    report = learning_outcome(capture_snapshot(tmp_path), tmp_path)
    states = ("duplicate", "saved", "unsaved", "save_unconfirmed")
    proposals = tuple(
        report.proposals[0].model_copy(
            update={
                "proposal_id": f"{index:064x}",
                "disposition": state,
                "actual_paths": (report.proposals[0].intended_path,)
                if state == "saved"
                else (),
            }
        )
        for index, state in enumerate(states)
    )
    report = report.model_copy(
        update={
            "proposals": proposals,
            "report_status": "finalized",
            "prepared_copies": ("summary", "terminal"),
            "summary_delivery": "finalized",
            "terminal_delivery": "emitted",
        }
    )
    assert report.counts() == {
        "validated_extracted_count": 4,
        "new_proposal_count": 3,
        "duplicate_count": 1,
        "saved_count": 1,
        "added_count": 1,
        "updated_count": 0,
        "unsaved_count": 1,
        "unconfirmed_count": 1,
        "manual_action_count": 2,
        "new_review_items_emitted": 3,
        "save_status": "unconfirmed",
    }

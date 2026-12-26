"""A changed baseline stops writes; a fresh read can confirm existing advice."""

import asyncio
import errno

import pytest

from crewplane.artifacts.memory.reports import read_outcome
from crewplane.cli.memory import learning, learning_revalidation
from crewplane.core.memory.learning import LearningOutcome
from tests.helpers.memory import REMINDER_CASES, lesson_document
from tests.helpers.memory_runtime import setup_parent, write_extraction
from tests.helpers.platforms import requires_project_memory

pytestmark = requires_project_memory


@pytest.mark.parametrize("amended", [False, pytest.param(True, marks=pytest.mark.race)])
def test_late_approval_is_rechecked_before_its_replacement(
    tmp_path, monkeypatch, amended
):
    from pathlib import Path

    from crewplane.core.memory.lesson_comparison import LessonComparison
    from crewplane.core.memory.sections import section_markdown
    from tests.helpers.memory import replacement_decision
    from tests.helpers.memory_publication import save_topic

    old = "Require one reviewer."
    new = "Require two reviewers."
    decision = replacement_decision(old, new)
    config, parent, packet, fixtures, console = setup_parent(
        tmp_path, evidence_link=("Review detail. " * 400) + decision
    )
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    save_topic(tmp_path, "original", None, old)
    target = section_markdown(root.name, root.read_bytes())[-1]
    source = packet.evidence[0]
    (addition,) = write_extraction(fixtures, packet).lessons
    (update,) = write_extraction(
        fixtures,
        packet,
        title="Review",
        body=new,
        comparison=LessonComparison(
            decision="replace",
            section_ids=(target.identity,),
            authority_evidence_id=source.evidence_id,
            authority_quote=decision,
        ),
    ).lessons
    document = lesson_document(update, addition)
    (fixtures / "extract.md").write_bytes(
        f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
    )
    extract = learning.execute_extraction

    async def amend_source(*args):
        result = await extract(*args)
        path = Path(source.source_locator)
        assert path.is_relative_to(parent.stages_dir)
        path.write_bytes(path.read_bytes() + b"\nAmended after extraction.")
        return result

    assert source.excerpt.index(decision) > 4096
    if amended:
        monkeypatch.setattr(learning, "execute_extraction", amend_source)
    outcome = asyncio.run(learning.learn_from_run(config, parent, console))
    assert outcome == read_outcome(parent.results_dir)
    assert [p.disposition for p in outcome.proposals] == [
        "unsaved" if amended else "saved",
        "saved",
    ]
    assert (old in root.read_text()) is amended
    assert (new in root.read_text()) is not amended
    assert addition.body in root.read_text()


@pytest.mark.race
@pytest.mark.parametrize("already_applied", [False, True])
def test_changed_snapshot_reports_each_proposal_without_reextracting(
    tmp_path, monkeypatch, already_applied
):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    (candidate,) = write_extraction(fixtures, packet).lessons
    independent = candidate.model_copy(
        update={"body": "Always release the writer lock."}
    )
    document = lesson_document(candidate, candidate, independent)
    (fixtures / "extract.md").write_bytes(
        (
            "```crewplane-memory-candidates\n" + document.model_dump_json() + "\n```"
        ).encode()
    )
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    changed = canonical.read_bytes() + b"\n- Keep the editor's changes.\n"
    if already_applied:
        changed += f"\n- {candidate.body}\n".encode()
    extract = learning.execute_extraction
    calls = []

    async def edit_after_extraction(*args):
        calls.append(args[-1])
        assert len(calls) == 1
        result = await extract(*args)
        canonical.write_bytes(changed)
        return result

    monkeypatch.setattr(learning, "execute_extraction", edit_after_extraction)
    outcome = asyncio.run(learning.learn_from_run(config, parent, console))
    assert calls and canonical.read_bytes() == changed
    assert read_outcome(parent.results_dir) == outcome
    owner, repeat, unresolved = outcome.proposals
    assert (unresolved.disposition, unresolved.reason) == ("unsaved", "source_changed")
    assert unresolved.markdown in parent.summary_path.read_text()
    assert outcome.counts()["saved_count"] == 0
    if already_applied:
        assert owner.disposition == repeat.disposition == "duplicate"
        assert owner.actual_paths == repeat.actual_paths == (str(canonical),)
        assert owner.duplicate_of is repeat.duplicate_of is None
    else:
        assert (
            owner.disposition == "unsaved" and repeat.duplicate_of == owner.proposal_id
        )


def test_journal_io_failure_does_not_trigger_source_reconciliation(
    tmp_path, monkeypatch
):
    from crewplane.artifacts.memory import writer

    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    original = canonical.read_bytes()

    def fail_journal(directory, journal):
        del directory, journal
        raise OSError(errno.EIO, "Temporary journal I/O failure")

    def forbidden(*args):
        raise AssertionError(f"Unexpected source recheck: {len(args)} arguments")

    monkeypatch.setattr(writer, "write_journal", fail_journal)
    monkeypatch.setattr(learning, "fresh_snapshot", forbidden)
    outcome = asyncio.run(learning.learn_from_run(config, parent, console))
    (proposal,) = outcome.proposals
    assert (proposal.disposition, proposal.reason) == (
        "unsaved",
        "journal_write_failed",
    )
    assert canonical.read_bytes() == original
    assert read_outcome(parent.results_dir) == outcome


@pytest.mark.parametrize("changed", ["checkout", "directory", "disabled"])
def test_fresh_snapshot_rejects_identity_or_permission_change(
    tmp_path, monkeypatch, changed
):
    from dataclasses import replace

    from crewplane.artifacts.memory.snapshot import capture_snapshot
    from tests.helpers.memory import initialize_memory

    initialize_memory(tmp_path)
    baseline = capture_snapshot(tmp_path)
    if changed == "directory":
        directory = tmp_path / ".crewplane/memory"
        directory.rename(directory.with_name("previous-memory"))
        directory.mkdir()
        (directory / "MEMORY.md").write_text("# Project memory\n")
    elif changed == "checkout":
        monkeypatch.setattr(
            learning_revalidation,
            "capture_snapshot",
            lambda project: replace(baseline, checkout=(str(project), "changed")),
        )
    with pytest.raises(ValueError):
        asyncio.run(
            learning_revalidation.fresh_snapshot(
                baseline, lambda: changed != "disabled"
            )
        )


@pytest.mark.parametrize(("advice", "qualified", "same_rule"), REMINDER_CASES)
def test_reconciliation_requires_the_full_advice(
    tmp_path, advice, qualified, same_rule
):
    from crewplane.artifacts.memory.snapshot import capture_snapshot
    from crewplane.core.memory.lesson_comparison import SectionRevision
    from tests.helpers.memory import initialize_memory, learning_outcome, memory_bullet

    root = initialize_memory(tmp_path)
    empty = capture_snapshot(tmp_path)
    outcome = learning_outcome(empty, tmp_path)
    pending = outcome.proposals[0].unsaved("source_changed")
    addition = pending.model_copy(update={"markdown": memory_bullet(qualified)})
    root.write_bytes(memory_bullet(advice).encode())
    baseline = capture_snapshot(tmp_path)
    result = learning_revalidation.reconcile_changed_sources(
        empty, baseline, outcome.model_copy(update={"proposals": (addition,)})
    )
    assert result.proposals == (addition,)

    (original,) = baseline.sections_by_path[root.name]
    outcome = learning_outcome(baseline, tmp_path)
    pending = outcome.proposals[0].unsaved("source_changed")
    update = pending.model_copy(
        update={
            "operation": "update",
            "target": SectionRevision.capture(original),
            "markdown": "- Use the revised check.",
        }
    )
    root.with_name("ops.md").write_bytes(memory_bullet(qualified).encode())
    root.write_bytes(update.markdown.encode())
    result = learning_revalidation.reconcile_changed_sources(
        baseline,
        capture_snapshot(tmp_path),
        outcome.model_copy(update={"proposals": (update,)}),
    )
    (proposal,) = result.proposals
    assert proposal.reason == ("source_changed" if same_rule else "already_present")


@pytest.mark.parametrize("operation", ["add", "update"])
@pytest.mark.parametrize("old_copy", [False, True])
def test_outcome_after_concurrent_markdown_edit(tmp_path, operation, old_copy):
    from unittest.mock import patch

    from crewplane.artifacts.memory.permissions import Permissions
    from crewplane.artifacts.memory.snapshot import capture_snapshot
    from crewplane.core.memory.lesson_comparison import SectionRevision
    from tests.helpers.memory import learning_outcome

    _, parent, _, _, _ = setup_parent(tmp_path)
    path = tmp_path / ".crewplane/memory/MEMORY.md"
    path.write_bytes(b"- Use one [check](https://example.org/guide).\n")
    baseline = capture_snapshot(tmp_path)
    (target,) = baseline.sections_by_path[path.name]
    outcome = learning_outcome(baseline, parent.results_dir)
    proposal = outcome.proposals[0].model_copy(
        update={
            "markdown": "- Use two checks.",
            "operation": operation,
            "target": SectionRevision.capture(target)
            if operation == "update"
            else None,
            "disposition": "unsaved",
            "reason": "source_changed",
        }
    )
    edited = (
        b"- Use one [check](https://example.org/ops/../guide).\n- Use two checks.\n"
        if old_copy
        else b"- Use **two** checks.\n"
    )
    path.write_bytes(edited)
    current = capture_snapshot(tmp_path)
    with patch.object(Permissions, "read", wraps=Permissions.read) as read:
        result = learning_revalidation.reconcile_changed_sources(
            baseline, current, outcome.model_copy(update={"proposals": (proposal,)})
        )
    assert read.call_count == int(operation == "update" and not old_copy)
    blocked = old_copy and operation == "update"
    assert result.proposals[0].reason == (
        "source_changed" if blocked else "already_present"
    )
    assert result.counts()["manual_action_count"] == int(blocked)
    assert path.read_bytes() == edited


@pytest.mark.parametrize("recorded", [False, True])
def test_replacements_share_one_permission_read_per_batch(tmp_path, recorded):
    from unittest.mock import patch

    from crewplane.artifacts.memory.permissions import Permission, Permissions
    from crewplane.artifacts.memory.snapshot import capture_snapshot
    from crewplane.core.memory.lesson_comparison import SectionRevision
    from crewplane.core.memory.models import digest_payload
    from tests.helpers.memory import initialize_memory, learning_outcome

    root = initialize_memory(tmp_path)
    root.write_bytes(b"- Use one check.\n- Retry once.\n")
    baseline = capture_snapshot(tmp_path)
    outcome = learning_outcome(baseline, tmp_path)
    pending = outcome.proposals[0].unsaved("source_changed")
    checks, retries = baseline.sections_by_path[root.name]
    updates = ((checks, "- Use two checks."), (retries, "- Retry twice."))
    proposals = tuple(
        pending.model_copy(
            update={
                "proposal_id": digest_payload(markdown),
                "operation": "update",
                "target": SectionRevision.capture(original),
                "markdown": markdown,
            }
        )
        for original, markdown in updates
    )
    root.write_bytes(b"- Use two checks.\n- Retry twice.\n")
    current = capture_snapshot(tmp_path)
    if recorded:
        _, winner = current.sections_by_path[root.name]
        replaced = digest_payload((baseline.snapshot_id, retries.identity))
        grant = Permission.issue(
            winner, "other", proposals[1].proposal_id, None, replaced
        )
        Permissions.read(current).persist(current, (grant,), lambda: None)

    with patch.object(Permissions, "read", wraps=Permissions.read) as read:
        result = learning_revalidation.reconcile_changed_sources(
            baseline, current, outcome.model_copy(update={"proposals": proposals})
        )

    read.assert_called_once_with(current)
    assert result.proposals == tuple(p.already_present(str(root)) for p in proposals)


@pytest.mark.parametrize("winner", ["- Use two checks.", "- Use three checks."])
def test_recorded_replacement_requires_a_unique_matching_winner(tmp_path, winner):
    from crewplane.artifacts.memory.permissions import Permission, Permissions
    from crewplane.artifacts.memory.snapshot import capture_snapshot
    from crewplane.core.memory.lesson_comparison import SectionRevision
    from crewplane.core.memory.models import digest_payload
    from tests.helpers.memory import initialize_memory, learning_outcome

    root = initialize_memory(tmp_path)
    root.write_bytes(b"- Use one check.\n")
    baseline = capture_snapshot(tmp_path)
    (original,) = baseline.sections_by_path[root.name]
    outcome = learning_outcome(baseline, tmp_path)
    pending = outcome.proposals[0].unsaved("source_changed")
    proposal = pending.model_copy(
        update={
            "operation": "update",
            "target": SectionRevision.capture(original),
            "markdown": "- Use two checks.",
        }
    )
    root.write_bytes(b"- Use two checks.\n")
    topic = root.with_name("checks.md")
    topic.write_bytes(f"{winner}\n".encode())
    current = capture_snapshot(tmp_path)
    (recorded,) = current.sections_by_path[topic.name]
    replaced = digest_payload((baseline.snapshot_id, original.identity))
    grant = Permission.issue(recorded, "other", proposal.proposal_id, None, replaced)
    Permissions.read(current).persist(current, (grant,), lambda: None)

    result = learning_revalidation.reconcile_changed_sources(
        baseline, current, outcome.model_copy(update={"proposals": (proposal,)})
    )

    assert result.proposals == (proposal,)


@pytest.mark.race
@pytest.mark.parametrize(
    "moved",
    [b"- Prior: Use one check.\n", b"* Prior: Use **one**\n  check.\n"],
)
def test_replacement_stays_unsaved_when_original_moves_to_another_file(tmp_path, moved):
    from crewplane.artifacts.memory.snapshot import capture_snapshot
    from crewplane.core.memory.lesson_comparison import SectionRevision
    from tests.helpers.memory import learning_outcome

    _, parent, _, _, _ = setup_parent(tmp_path)
    path = tmp_path / ".crewplane/memory/MEMORY.md"
    path.write_bytes(b"- Prior: Use one check.\n")
    baseline = capture_snapshot(tmp_path)
    (target,) = baseline.sections_by_path[path.name]
    outcome = learning_outcome(baseline, parent.results_dir)
    proposal = outcome.proposals[0].model_copy(
        update={
            "markdown": "- Prior: Use two checks.",
            "operation": "update",
            "target": SectionRevision.capture(target),
            "disposition": "unsaved",
            "reason": "source_changed",
        }
    )
    path.with_name("staging.md").write_bytes(moved)
    path.write_bytes(b"- Prior: Use two checks.\n")
    result = learning_revalidation.reconcile_changed_sources(
        baseline,
        capture_snapshot(tmp_path),
        outcome.model_copy(update={"proposals": (proposal,)}),
    )

    assert result.proposals[0].disposition == "unsaved"
    assert not result.proposals[0].actual_paths
    assert result.counts()["manual_action_count"] == 1


@pytest.mark.parametrize(
    ("existing_peer", "prefix", "duplicate", "replace_topic"),
    [
        ("", "", True, False),
        ("", "- Keep a separate rule.\n", True, False),
        ("", "- Prior: Use two checks.\n", False, False),
        ("", "- Prior: Use one check.\n", False, False),
        pytest.param(
            "- Prior: Use two checks.\n",
            "- Prior: Use only the first check.\n",
            False,
            False,
            id="human-edit-leaves-preexisting-match",
        ),
        pytest.param(
            "- Prior: Use two [checks](checks.md#rollback).\n",
            "",
            False,
            True,
            id="human-edit-leaves-preexisting-alias",
            marks=pytest.mark.race,
        ),
    ],
)
def test_concurrently_applied_update_becomes_duplicate_without_dangling_alias(
    tmp_path, monkeypatch, existing_peer, prefix, duplicate, replace_topic
):
    from crewplane.artifacts.memory.snapshot import capture_snapshot
    from crewplane.core.memory.lesson_comparison import SectionRevision
    from crewplane.core.memory.sections import section_markdown
    from tests.helpers.memory import learning_outcome

    _, parent, _, _, _ = setup_parent(tmp_path)
    path = tmp_path / ".crewplane/memory/MEMORY.md"
    proposed = "- Prior: Use two checks."
    current = proposed
    if replace_topic:
        from tests.helpers.memory import write_topic_case_variants

        topic = path.with_name("checks.md")
        write_topic_case_variants(topic, monkeypatch, True)
        current = existing_peer.rstrip()
        proposed = current.replace("checks.md", "CHECKS.md")
    path.write_bytes(
        f"# Project memory\n\n- Prior: Use one check.\n{existing_peer}".encode()
    )
    baseline = capture_snapshot(tmp_path)
    section = section_markdown(baseline.root_path, baseline.root_file.data)[0]
    original = learning_outcome(baseline, parent.results_dir)
    owner = original.proposals[0].model_copy(
        update={
            "title": "Prior",
            "markdown": proposed,
            "operation": "update",
            "target": SectionRevision.capture(section),
            "disposition": "unsaved",
            "reason": "source_changed",
        }
    )
    alias = owner.model_copy(
        update={
            "proposal_id": "e" * 64,
            "disposition": "duplicate",
            "duplicate_of": owner.proposal_id,
            "reason": "duplicate_proposal",
        }
    )
    original = original.model_copy(update={"proposals": (owner, alias)})
    path.write_bytes(f"# Project memory\n\n{prefix}{current}\n".encode())
    if replace_topic:
        staged = tmp_path / "staged.md"
        staged.write_bytes(topic.read_bytes())
        staged.replace(topic)

    outcome = learning_revalidation.reconcile_changed_sources(
        baseline, capture_snapshot(tmp_path), original
    )
    if not duplicate:
        assert outcome.proposals[0].disposition == "unsaved"
        assert not outcome.proposals[1].actual_paths
        return
    assert LearningOutcome.model_validate(outcome.model_dump()) == outcome
    assert all(p.disposition == "duplicate" for p in outcome.proposals)
    assert all(p.duplicate_of is None for p in outcome.proposals)
    assert all(p.actual_paths == (str(path),) for p in outcome.proposals)
    assert outcome.counts()["saved_count"] == 0

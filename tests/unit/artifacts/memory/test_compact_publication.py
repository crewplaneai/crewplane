"""Compact lesson and proof-gated publication contracts."""

import asyncio
import errno
import io
import json
import os
from pathlib import Path
from urllib.parse import unquote

import pytest
from rich.console import Console

from crewplane.artifacts.memory import publication_io
from crewplane.artifacts.memory.lesson_publication import prepare_publication
from crewplane.artifacts.memory.lesson_update import authorize_updates, replace_sections
from crewplane.artifacts.memory.permissions import PermissionObservation, Permissions
from crewplane.artifacts.memory.publication_journal import read_journal
from crewplane.artifacts.memory.reports import (
    JOURNAL,
    RECEIPT,
    bind_attempt,
    read_outcome,
)
from crewplane.artifacts.memory.snapshot import capture_snapshot
from crewplane.artifacts.memory.writer import save_lessons
from crewplane.cli.memory.learning import publish_learning_outcome
from crewplane.cli.memory.learning_report import (
    finalize_delivery,
    prepare_delivery,
    render_learning,
)
from crewplane.core.memory.lesson_comparison import LessonComparison, SectionRevision
from crewplane.core.memory.models import PARTIAL_VERIFICATION
from crewplane.core.memory.proposal_batch_classifier import ProposalBatchClassifier
from crewplane.core.memory.sections import section_markdown
from tests.helpers.memory import (
    LIST_ITEM_PREFIXES,
    REMINDER_CASES,
    evidence_receipt,
    initialize_memory,
    learning_outcome,
    memory_bullet,
    replacement_decision,
    write_memory_directory_variant,
    write_topic_case_variants,
    write_topic_variants,
)
from tests.helpers.memory_publication import save_topic
from tests.helpers.platforms import requires_project_memory

pytestmark = requires_project_memory


def current_permissions(snapshot):
    return Permissions.read(snapshot).matching(snapshot)


def bind_permissions(snapshot, outcome):
    return authorize_updates(outcome, current_permissions(snapshot))


def retained_run(root, snapshot, key="initial", topic=None):
    results = root / ".crewplane/execution-results" / key
    stages = root / ".crewplane/execution-stages" / key
    results.mkdir(parents=True)
    (stages / "manifests/memory").mkdir(parents=True)
    (stages / "logs").mkdir()
    summary = stages / "logs/summary.md"
    summary.write_bytes(b"# Workflow result\n\nSucceeded.\n")
    outcome = learning_outcome(snapshot, results, title=key, topic=topic)
    outcome = outcome.model_copy(update={"summary_path": str(summary)})
    bind_attempt(stages, outcome.identity)
    return results, stages, outcome


def authority(root, text):
    path = root / ".crewplane/execution-results/decision.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())
    return evidence_receipt(text).model_copy(update={"source_locator": str(path)})


def replacement(
    snapshot,
    outcome,
    item=None,
    target_body="lesson about initial.",
    markdown="- Use two checks. Keep the fallback on older releases.",
    path=None,
):
    section = next(
        s
        for s in snapshot.sections_by_path[path or snapshot.root_path]
        if target_body in s.markdown
    )
    if item is None:
        item = authority(
            snapshot.project_root, replacement_decision(section.content, markdown)
        )
    proposal = outcome.proposals[0].model_copy(
        update={
            "operation": "update",
            "target": SectionRevision.capture(section),
            "intended_path": str(
                snapshot.project_root / ".crewplane/memory" / section.path
            ),
            "markdown": markdown,
            "comparison": LessonComparison(
                decision="replace",
                section_ids=(section.identity,),
                authority_evidence_id=item.evidence_id,
                authority_quote=item.quote,
            ),
            "evidence": (item.binding(),),
        }
    )
    return bind_permissions(
        snapshot, outcome.model_copy(update={"proposals": (proposal,)})
    )


async def save_initial(root, markdown=None, topic=None, key="initial"):
    initialize_memory(root)
    baseline = capture_snapshot(root)
    results, stages, outcome = retained_run(root, baseline, key, topic)
    if markdown is not None:
        outcome = outcome.model_copy(
            update={
                "proposals": (
                    outcome.proposals[0].model_copy(update={"markdown": markdown}),
                )
            }
        )
    planned = prepare_publication(baseline, outcome).outcome
    console = Console(file=io.StringIO())
    pending = prepare_delivery(stages, results, planned, console)
    saved = await save_lessons(baseline, pending, results)
    finalized = finalize_delivery(stages, results, saved, console)
    assert finalized.proposals[0].disposition == "saved"
    return results, finalized


@pytest.mark.parametrize("scenario", ["empty", "duplicate", "update"])
def test_publication_skips_append_screen_without_pending_additions(
    tmp_path, monkeypatch, scenario
):
    from unittest.mock import Mock

    from crewplane.artifacts.memory import lesson_append

    asyncio.run(save_initial(tmp_path))
    baseline = capture_snapshot(tmp_path)
    _, _, outcome = retained_run(tmp_path, baseline, "prepare")
    if scenario == "empty":
        outcome = outcome.model_copy(update={"proposals": ()})
    elif scenario == "duplicate":
        duplicate = outcome.proposals[0].model_copy(update={"disposition": "duplicate"})
        outcome = outcome.model_copy(update={"proposals": (duplicate,)})
    else:
        outcome = replacement(baseline, outcome)
    monkeypatch.setattr(
        lesson_append, "screen_append", Mock(side_effect=AssertionError)
    )

    publication = prepare_publication(baseline, outcome)

    if scenario == "update":
        assert len(publication.operations) == 1
        assert publication.operations[0].stage == "update"
    else:
        assert publication.outcome == outcome
        assert not publication.operations


@pytest.mark.parametrize("reverse", [False, True])
def test_publication_prefers_first_proposal_when_only_one_fits(
    tmp_path, monkeypatch, reverse
):
    root = initialize_memory(tmp_path)
    baseline = capture_snapshot(tmp_path)
    _, _, outcome = retained_run(tmp_path, baseline)
    first = outcome.proposals[0].model_copy(update={"markdown": "- Verify backups."})
    second = first.model_copy(
        update={"proposal_id": "e" * 64, "markdown": "- Review release logs."}
    )
    if reverse:
        first, second = second, first
    monkeypatch.setattr(publication_io, "SOURCE_LIMIT", len(root.read_bytes()) + 30)

    prepared = prepare_publication(
        baseline, outcome.model_copy(update={"proposals": (first, second)})
    )

    assert prepared.outcome.proposals == (first, second.unsaved("capacity_limit"))
    assert prepared.operations[0].proposals == (first.proposal_id,)
    assert tuple(prepared.results) == (first.proposal_id,)


@pytest.mark.parametrize(
    "history",
    [
        "finalized",
        "prepared",
        "missing",
        "invalid",
        "missing_journal",
        "missing_journal_and_origin_receipt",
        "receipt_only",
        "restored_save_journal",
        "restored_save_without_update_receipt",
        "invalid_journal",
        "invalid_journal_without_receipt",
        "invalid_receipt_without_journal",
        "foreign_journal",
        "unreadable_journal",
        "unreadable_receipt",
        "archived_stages",
        "wrong_attempt",
    ],
)
def test_observed_replacement_retires_ownership_of_a_human_restored_bullet(
    tmp_path, monkeypatch, history
):
    from crewplane.artifacts.memory.organizer import organize_lessons

    async def scenario():
        old_rule = "- Run one staging check."
        new_rule = "- Run two staging checks."
        older, _ = await save_initial(
            tmp_path, markdown=old_rule, topic="Staging", key="older"
        )
        os.utime(older / JOURNAL, ns=(1_000_000_000,) * 2)
        path = tmp_path / ".crewplane/memory/MEMORY.md"
        path.write_bytes(b"# Project memory\n")
        origin, _ = await save_initial(tmp_path, markdown=old_rule, topic="Staging")
        original = path.read_bytes()
        baseline = capture_snapshot(tmp_path)
        results, stages, pending = retained_run(tmp_path, baseline, "first-update")
        pending = replacement(
            baseline, pending, target_body=old_rule, markdown=new_rule
        )
        planned = prepare_publication(baseline, pending).outcome
        console = Console(file=io.StringIO())
        prepared = prepare_delivery(stages, results, planned, console)
        saved = await save_lessons(baseline, prepared, results)
        assert saved.proposals[0].disposition == "saved"
        assert read_journal(results).operations[0].observed
        if history == "prepared":
            assert read_outcome(results).proposals[0].disposition == "pending"
        else:
            finalize_delivery(stages, results, saved, console)
            if history == "missing":
                (results / RECEIPT).unlink()
            elif history == "invalid":
                (results / RECEIPT).write_bytes(b"{")
            elif history in {"missing_journal", "missing_journal_and_origin_receipt"}:
                (results / JOURNAL).unlink()
                if history == "missing_journal_and_origin_receipt":
                    (origin / RECEIPT).unlink()
            elif history in {
                "restored_save_journal",
                "restored_save_without_update_receipt",
            }:
                restored_at = (results / JOURNAL).stat().st_mtime_ns + 2_000_000_000
                os.utime(older / JOURNAL, ns=(restored_at, restored_at))
                if history == "restored_save_without_update_receipt":
                    (results / RECEIPT).unlink()
            elif history in {"invalid_journal", "invalid_journal_without_receipt"}:
                (results / JOURNAL).write_bytes(b"{")
                if history == "invalid_journal_without_receipt":
                    (results / RECEIPT).unlink()
            elif history == "invalid_receipt_without_journal":
                (results / RECEIPT).write_bytes(b"{")
                (results / JOURNAL).unlink()
            elif history == "foreign_journal":
                (results / JOURNAL).write_bytes((origin / JOURNAL).read_bytes())
            elif history in {"unreadable_journal", "unreadable_receipt"}:
                from crewplane.artifacts.memory import reports

                denied = JOURNAL if history == "unreadable_journal" else RECEIPT
                (results / (RECEIPT if denied == JOURNAL else JOURNAL)).unlink()
                blocked = results / denied
                read = reports.read_contained_bytes

                def fail_read(root, relative, limit):
                    if root / relative == blocked:
                        raise PermissionError
                    return read(root, relative, limit)

                monkeypatch.setattr(reports, "read_contained_bytes", fail_read)
            elif history == "receipt_only":
                (results / JOURNAL).unlink()
                stages.rename(tmp_path / "archived-stages")
            elif history == "archived_stages":
                stages.rename(tmp_path / "archived-stages")
            elif history == "wrong_attempt":
                attempt = stages / "manifests/memory/learning-attempt.json"
                attempt.unlink()
                bind_attempt(
                    stages, saved.identity.model_copy(update={"attempt_id": "f" * 32})
                )
        assert new_rule.encode() in path.read_bytes()
        assert current_permissions(capture_snapshot(tmp_path))

        path.write_bytes(original)
        baseline = capture_snapshot(tmp_path)
        results, stages, pending = retained_run(tmp_path, baseline, "second-update")
        pending = replacement(
            baseline,
            pending,
            target_body=old_rule,
            markdown="- Run three staging checks.",
        )
        planned = prepare_publication(baseline, pending).outcome
        prepared = prepare_delivery(stages, results, planned, console)
        result = await save_lessons(baseline, prepared, results)
        (proposal,) = result.proposals
        assert (proposal.disposition, proposal.reason) == (
            "unsaved",
            "replacement_permission_unavailable",
        )
        assert path.read_bytes() == original

        topic = path.with_name("staging.md")
        topic.write_bytes(b"# Staging\n")
        baseline = capture_snapshot(tmp_path)
        results, stages, pending = retained_run(tmp_path, baseline, "unrelated")
        planned = prepare_publication(baseline, pending).outcome
        prepared = prepare_delivery(stages, results, planned, console)
        saved = await save_lessons(baseline, prepared, results)
        assert saved.proposals[0].disposition == "saved"
        await organize_lessons(tmp_path, results, saved)
        assert old_rule.encode() in path.read_bytes()
        assert topic.read_bytes() == b"# Staging\n"

    asyncio.run(scenario())


@pytest.mark.parametrize("missing", ["receipt", "stage"])
@pytest.mark.parametrize("archive_first", [True, False])
def test_archived_update_preserves_unrelated_permissions(
    tmp_path, missing, archive_first
):
    from crewplane.artifacts.memory.organizer import organize_lessons

    async def scenario():
        root = initialize_memory(tmp_path)
        policy = root.with_name("policy.md")
        policy.write_bytes(b"# Policy\n")
        console = Console(file=io.StringIO())
        other, original = await save_initial(
            tmp_path, "- Require review.", topic="Policy", key="other"
        )
        moved = await organize_lessons(tmp_path, other, original)
        finalize_delivery(
            Path(original.summary_path).parent.parent, other, moved, console
        )
        await save_initial(tmp_path)
        await save_initial(tmp_path, "- Check logs.", key="logs")
        before = root.read_bytes()
        baseline = capture_snapshot(tmp_path)
        results, stages, outcome = retained_run(tmp_path, baseline, "update")
        planned = prepare_publication(baseline, replacement(baseline, outcome))
        prepared = prepare_delivery(stages, results, planned.outcome, console)
        saved = await save_lessons(baseline, prepared, results)
        finalize_delivery(stages, results, saved, console)
        assert saved.counts()["updated_count"] == 1
        archived = results / RECEIPT if missing == "receipt" else stages
        if archive_first:
            archived.rename(tmp_path / "archived")
        later, _ = await save_initial(tmp_path, "- Check replicas.", key="later")
        if not archive_first:
            archived.rename(tmp_path / "archived")

        root.write_bytes(before + b"\n- Check replicas.\n")
        baseline = capture_snapshot(tmp_path)
        previous, untouched, fresh = baseline.sections_by_path[root.name]
        (independent,) = baseline.sections_by_path[policy.name]
        assert current_permissions(baseline).keys() == {
            fresh.identity,
            untouched.identity,
            independent.identity,
        }
        assert previous.identity not in current_permissions(baseline)

        results, _, outcome = retained_run(tmp_path, baseline, "change-replicas")
        proposal = replacement(
            baseline,
            outcome,
            target_body="Check replicas.",
            markdown="- Check all replicas.",
        )
        updated = await save_lessons(
            baseline, prepare_publication(baseline, proposal).outcome, results
        )
        assert updated.counts()["updated_count"] == 1
        assert root.read_bytes() == before + b"\n- Check all replicas.\n"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "restore_first, archive_original",
    [(False, False), (True, False), (False, True)],
    ids=["after-save", "before-save", "original-temporarily-archived"],
)
@pytest.mark.parametrize("missing", [None, JOURNAL, RECEIPT])
def test_unrelated_save_preserves_retirement_after_update_is_archived(
    tmp_path, restore_first, archive_original, missing
):
    async def scenario():
        old = "- Keep one staging backup."
        new = "- Keep two staging backups."
        original, initial = await save_initial(tmp_path, old)
        path = Path(initial.proposals[0].intended_path)
        baseline = capture_snapshot(tmp_path)
        results, stages, outcome = retained_run(tmp_path, baseline, "update")
        update = replacement(baseline, outcome, target_body=old, markdown=new)
        console = Console(file=io.StringIO())
        planned = prepare_publication(baseline, update).outcome
        prepared = prepare_delivery(stages, results, planned, console)
        saved = await save_lessons(baseline, prepared, results)
        finalize_delivery(stages, results, saved, console)
        assert new.encode() in path.read_bytes()

        if missing:
            (results / missing).unlink()
        if restore_first:
            path.write_bytes(baseline.root_file.data)
        archived = tmp_path / "archived-original"
        if archive_original:
            original.rename(archived)
        later, carried = await save_initial(tmp_path, "- Verify imports.", key="later")
        assert carried.counts()["added_count"] == 1
        if archive_original:
            archived.rename(original)
        if not restore_first:
            path.write_bytes(path.read_bytes().replace(new.encode(), old.encode()))
        restored = path.read_bytes()
        results.rename(tmp_path / "archived-results")
        stages.rename(tmp_path / "archived-stages")

        current = capture_snapshot(tmp_path)
        results, _, pending = retained_run(tmp_path, current, "next")
        update = replacement(
            current, pending, target_body=old, markdown="- Keep three staging backups."
        )
        final = await save_lessons(current, update, results)
        assert final.proposals[0].reason == "replacement_permission_unavailable"
        assert path.read_bytes() == restored
        (remaining,) = current_permissions(current)
        assert remaining == next(
            s.identity
            for s in current.lesson_matcher.sections
            if "Verify imports." in s.markdown
        )

    asyncio.run(scenario())


def test_restoring_an_update_journal_preserves_a_later_save_of_the_same_text(tmp_path):
    async def scenario():
        _, initial = await save_initial(tmp_path)
        baseline = capture_snapshot(tmp_path)
        results, stages, pending = retained_run(tmp_path, baseline, "update")
        console = Console(file=io.StringIO())
        planned = prepare_publication(baseline, replacement(baseline, pending))
        prepared = prepare_delivery(stages, results, planned.outcome, console)
        saved = await save_lessons(baseline, prepared, results)
        assert saved.counts()["updated_count"] == 1
        finalize_delivery(stages, results, saved, console)

        original = initial.proposals[0]
        path = Path(original.intended_path)
        path.write_bytes(b"# Project memory\n")
        later, _ = await save_initial(tmp_path, original.markdown, key="relearned")
        restored_at = (later / JOURNAL).stat().st_mtime_ns + 2_000_000_000
        os.utime(results / JOURNAL, ns=(restored_at, restored_at))

        baseline = capture_snapshot(tmp_path)
        results, _, pending = retained_run(tmp_path, baseline, "next")
        update = replacement(baseline, pending, markdown="- Run three staging checks.")
        planned = prepare_publication(baseline, update)
        saved = await save_lessons(baseline, planned.outcome, results)
        assert saved.counts()["updated_count"] == 1
        assert saved.proposals[0].permission_id == update.proposals[0].permission_id
        assert b"- Run three staging checks." in path.read_bytes()

    asyncio.run(scenario())


@pytest.mark.race
@pytest.mark.parametrize(
    ("filing", "authorized_first", "different_winner"),
    [
        ("root", False, False),
        ("immediate", False, False),
        ("immediate", True, False),
        ("later", False, False),
        ("root", False, True),
        ("immediate", False, True),
        ("later", False, True),
    ],
    ids=[
        "root",
        "topic",
        "already-authorized",
        "later-filing",
        "unrelated-root",
        "unrelated-topic",
        "unrelated-later-filing",
    ],
)
def test_concurrent_update_rechecks_retired_ownership(
    tmp_path, filing, authorized_first, different_winner
):

    async def scenario():
        old = "- Run one staging check."
        new = "- Run two staging checks."
        await save_initial(tmp_path, markdown=old)
        root = tmp_path / ".crewplane/memory/MEMORY.md"
        topic = root.with_name("staging.md")
        destination = topic if filing == "immediate" else root
        if filing == "immediate":
            topic.write_bytes(b"# Staging\n")
        if different_winner:
            destination.write_bytes(destination.read_bytes() + f"\n{new}\n".encode())
        baseline = capture_snapshot(tmp_path)
        console = Console(file=io.StringIO())

        def prepare(key, advice):
            results, stages, pending = retained_run(tmp_path, baseline, key, "Staging")
            update = replacement(baseline, pending, target_body=old, markdown=advice)
            return stages, results, update

        async def publish(stages, results, update, snapshot=baseline):
            outcome = await publish_learning_outcome(
                tmp_path, stages, results, update, snapshot, console, None
            )
            assert read_outcome(results) == outcome
            return outcome

        # The winner can retire the old revision before authorization or between
        # authorization and publication planning.
        second = prepare("second", new) if authorized_first else None
        winning_rule = "- Run three staging checks." if different_winner else new
        winner = await publish(*prepare("first", winning_rule))
        assert winner.counts()["updated_count"] == 1
        assert winner.proposals[0].actual_paths == (str(destination),)
        if filing == "later":
            topic.write_bytes(b"# Staging\n")
            fresh = capture_snapshot(tmp_path)
            results, stages, later = retained_run(tmp_path, fresh, "later")
            filed = await publish(stages, results, later, fresh)
            assert filed.organization_status == "succeeded"
            assert winning_rule.encode() in topic.read_bytes()
            destination = topic
        before = {p: p.read_bytes() for p in root.parent.glob("*.md")}
        grants = Permissions.read(capture_snapshot(tmp_path)).entries
        assert grants
        other = await publish(*(second or prepare("second", new)))
        assert Permissions.read(capture_snapshot(tmp_path)).entries == grants
        assert {p: p.read_bytes() for p in root.parent.glob("*.md")} == before
        assert other.counts()["saved_count"] == 0
        (proposal,) = other.proposals
        if different_winner:
            assert proposal.disposition == "unsaved"
            assert not proposal.actual_paths
        else:
            assert proposal.disposition == "duplicate"
            assert proposal.reason == "already_present"
            assert proposal.actual_paths == (str(destination),)
            assert other.counts()["manual_action_count"] == 0

    asyncio.run(scenario())


def save_release_rule(project, markdown):
    from crewplane.artifacts.memory.organizer import organize_lessons
    from crewplane.artifacts.memory.reports import save_outcome

    root = initialize_memory(project)
    topic = root.with_name("release.md")
    topic.write_bytes(b"# Release\n")
    results, saved = save_topic(
        project, "release", "Release", markdown.removeprefix("- ")
    )
    moved = asyncio.run(organize_lessons(project, results, saved))
    save_outcome(results, moved)
    assert moved.proposals[0].actual_paths == (str(topic),)
    return root, topic


@pytest.mark.parametrize("addition_first", [False, True])
@pytest.mark.parametrize("qualified", ["original", "addition"])
@pytest.mark.parametrize("placement", ["before", "after"])
def test_addition_cannot_restore_superseded_rule_with_different_reminder(
    tmp_path, addition_first, qualified, placement
):
    rule = "Keep one backup."
    reminder = (
        f"{PARTIAL_VERIFICATION} {rule}"
        if placement == "before"
        else f"{rule}\n  {PARTIAL_VERIFICATION}"
    )
    original = reminder if qualified == "original" else rule
    repeated = reminder if qualified == "addition" else rule
    asyncio.run(save_initial(tmp_path, f"- {original}"))
    baseline = capture_snapshot(tmp_path)
    results, stages, batch = retained_run(tmp_path, baseline, "backups")
    update = replacement(
        baseline, batch, target_body=rule, markdown="- Keep two backups."
    ).proposals[0]
    addition = batch.proposals[0].model_copy(
        update={"proposal_id": "a" * 64, "markdown": f"- {repeated}"}
    )
    proposals = (addition, update) if addition_first else (update, addition)
    final = publish_alias_batch(baseline, results, stages, batch, proposals)
    saved, blocked = sorted(final, key=lambda p: p.operation == "add")
    assert saved.disposition == "saved"
    assert (blocked.disposition, blocked.reason) == (
        "unsaved",
        "replacement_would_duplicate_rule",
    )
    assert not blocked.actual_paths
    assert Path(saved.intended_path).read_bytes() == baseline.root_file.data.replace(
        f"- {original}".encode(), update.markdown.encode()
    )
    assert len(current_permissions(capture_snapshot(tmp_path))) == 1


@pytest.mark.parametrize("addition_first", [False, True])
@pytest.mark.parametrize(
    "step, suffix",
    [
        ("1. Keep two backups.{}", f" {PARTIAL_VERIFICATION}"),
        ("- Policy:\n    - Keep two backups.{}", f" {PARTIAL_VERIFICATION}"),
        ("1. Keep two backups.{}", f"\n  2. {PARTIAL_VERIFICATION}"),
        ("1. Keep two copies.{}", f"\n  2. ### {PARTIAL_VERIFICATION}"),
        ("1. Keep two copies.{}", f"\n  2. <h3>{PARTIAL_VERIFICATION}</h3>"),
        ("1. Keep two copies.{}", f"\n  2. <p>{PARTIAL_VERIFICATION}</p>"),
        ("1. Keep two copies.{}", f"\n  2. <div>{PARTIAL_VERIFICATION}</div>"),
        ("1. Keep two copies.{}", f"\n  2. <li>{PARTIAL_VERIFICATION}</li>"),
        ("Keep two copies.{}", f" ({PARTIAL_VERIFICATION})"),
        ("<div>Keep two copies.{}</div>", f" <p>{PARTIAL_VERIFICATION}</p>"),
        ("<div>{}Keep two copies.</div>", f"<p>{PARTIAL_VERIFICATION}</p> "),
        ("<div>Keep{} two copies.</div>", f" <p>{PARTIAL_VERIFICATION}</p>"),
        ("<div>Keep {}two copies.</div>", f"<p>{PARTIAL_VERIFICATION}</p>"),
        ("<div><p>Keep two copies.</p>{}</div>", PARTIAL_VERIFICATION),
        ("<div><p>Keep two copies.</p>{}</div>", f" <p>{PARTIAL_VERIFICATION}</p>"),
        ("<div>{}<p>Keep two copies.</p></div>", f"<p>{PARTIAL_VERIFICATION}</p> "),
        (
            "<div><p>Keep two copies.</p>{}<p>On staging.</p></div>",
            f" <p>{PARTIAL_VERIFICATION}</p> ",
        ),
        ("<div><p>Keep two copies.</p></div>{}", f"\n  {PARTIAL_VERIFICATION}"),
        ("<address>Keep two copies.</address>{}", f"\n  {PARTIAL_VERIFICATION}"),
        (
            "<div>Keep two copies.</div>\n{}  <p>Only on staging.</p>",
            f"  {PARTIAL_VERIFICATION}\n",
        ),
        (
            "<table>{}<tr><td>Keep two copies.</td></tr></table>",
            f"<tr><td>{PARTIAL_VERIFICATION}</td></tr>\n  ",
        ),
        (
            "<table>{}\n  <tr><td>Keep two copies.</td></tr></table>",
            f"<tr><td>{PARTIAL_VERIFICATION}</td></tr>",
        ),
        (
            "<table><caption>Backups</caption>{}<tr><td>Keep two copies.</td></tr></table>",
            f"<tr><td>{PARTIAL_VERIFICATION}</td></tr>\n  ",
        ),
        (
            "<table><caption>Backups</caption>{}\n  <tr><td>Keep two copies.</td></tr></table>",
            f"<tr><td>{PARTIAL_VERIFICATION}</td></tr>",
        ),
        (
            "<div>Keep two copies.</div>{}",
            f"\n  <table><tbody><tr><td>{PARTIAL_VERIFICATION}</td></tr></tbody></table>",
        ),
        (
            "<div>Keep two copies.</div>{}",
            f"\n    <table><tr><td>{PARTIAL_VERIFICATION}</td></tr></table>",
        ),
        (
            "Keep two copies.{}",
            f"\n  <table><tr><td>{PARTIAL_VERIFICATION}</td></tr></table>",
        ),
        *[
            (
                "Keep two copies.{}",
                f"\n  <table><{group}><tr><td>{PARTIAL_VERIFICATION}</td></tr>"
                f"</{group}></table>",
            )
            for group in ("thead", "tbody", "tfoot")
        ],
        *[
            (
                f"<table><{group}>{{}}\n    <tr><td>Keep two copies.</td></tr>"
                f"</{group}></table>",
                f"<tr><td>{PARTIAL_VERIFICATION}</td></tr>",
            )
            for group in ("thead", "tbody", "tfoot")
        ],
        (
            "<table><tr><td>Keep two copies.</td></tr>{}</table>",
            f"\n  <tr><td>{PARTIAL_VERIFICATION}</td></tr>",
        ),
        (
            "<table><tr><td>Keep two copies.</td>{}</tr></table>",
            f"<td>{PARTIAL_VERIFICATION}</td>",
        ),
        (
            "<ol><li>Keep two copies.</li>{}</ol>",
            f"<li><ul><li><p>{PARTIAL_VERIFICATION}</p></li></ul></li>",
        ),
        (
            "<ol>\n  <li>Keep two copies.</li>\n{}  </ol>",
            f"  <li><p>{PARTIAL_VERIFICATION}</p></li>\n",
        ),
        (
            "<ol>\n  <li>Keep two copies.</li>\n{}  </ol>",
            f"  <li>\n    <div><p>{PARTIAL_VERIFICATION}</p></div>\n  </li>\n",
        ),
        (
            "<ol><li><code>v2</code>{}Keep two copies.</li></ol>",
            f"<p>{PARTIAL_VERIFICATION}</p>",
        ),
        *[
            (
                f"<{tag}>{{}}{spacing}<li>Keep two copies.</li></{tag}>",
                f"<li>{PARTIAL_VERIFICATION}</li>" + ("" if spacing else "\n  "),
            )
            for tag in ("ol", "ul")
            for spacing in ("", "\n  ")
        ],
        ("<ol><li>Keep two copies.</li>{}</ol>", f"<li>{PARTIAL_VERIFICATION}</li>"),
        (
            "<ol>\n  <li>Keep two copies.</li>\n{}  </ol>",
            f"  <li>{PARTIAL_VERIFICATION}</li>\n",
        ),
        (
            "<ol>\n    <li>Keep  two copies.</li>\n{}    <li><code>v2</code></li>\n  </ol>",
            f"    <li>{PARTIAL_VERIFICATION}</li>  \n",
        ),
        (
            "1. <h3><strong>Keep two copies.</strong>{}</h3>",
            f" {PARTIAL_VERIFICATION}",
        ),
        ("1. Keep two backups.{}", f"\n     - {PARTIAL_VERIFICATION}"),
        (
            "1. Keep two `backups`.{}",
            "  \n     "
            + PARTIAL_VERIFICATION.replace(" invocation", "  \n     invocation"),
        ),
    ],
)
def test_nested_reminder_cannot_bypass_blocked_replacement(
    tmp_path, addition_first, step, suffix
):
    asyncio.run(save_initial(tmp_path, "- Keep one backup."))
    baseline = capture_snapshot(tmp_path)
    results, stages, batch = retained_run(tmp_path, baseline, "backups")
    template = f"- Backup procedure:\n  {step}"
    advice = template.format("")
    blocked = (
        replacement(
            baseline,
            batch,
            target_body="Keep one backup.",
            markdown=template.format(suffix),
        )
        .proposals[0]
        .unsaved("execution_warning_in_guidance")
    )
    addition = batch.proposals[0].model_copy(
        update={"proposal_id": "a" * 64, "markdown": advice}
    )
    order = (addition, blocked) if addition_first else (blocked, addition)
    classified = ProposalBatchClassifier(baseline.lesson_matcher).classify(
        order, frozenset(blocked.comparison.section_ids)
    )
    classified_by_id = {p.proposal_id: p for p in classified}
    assert classified_by_id[addition.proposal_id].duplicate_of == blocked.proposal_id

    final = publish_alias_batch(baseline, results, stages, batch, classified)
    by_id = {p.proposal_id: p for p in final}
    assert by_id[blocked.proposal_id].reason == "execution_warning_in_guidance"
    assert by_id[addition.proposal_id].duplicate_of == blocked.proposal_id
    assert Path(blocked.intended_path).read_bytes() == baseline.root_file.data


@pytest.mark.parametrize("warning_first", [True, False])
def test_equivalent_rejected_replacement_cannot_displace_clean_update(
    tmp_path, warning_first
):
    asyncio.run(save_initial(tmp_path, "- Keep one backup."))
    baseline = capture_snapshot(tmp_path)
    results, stages, batch = retained_run(tmp_path, baseline, "backups")
    update = replacement(
        baseline, batch, target_body="Keep one backup.", markdown="- Keep two backups."
    ).proposals[0]
    rejected = update.model_copy(
        update={
            "proposal_id": "a" * 64,
            "markdown": f"{update.markdown} {PARTIAL_VERIFICATION}",
            "qualifications": (PARTIAL_VERIFICATION,),
        }
    ).unsaved("execution_warning_in_guidance")
    order = (rejected, update) if warning_first else (update, rejected)
    classified = ProposalBatchClassifier(baseline.lesson_matcher).classify(
        order, frozenset(update.comparison.section_ids)
    )
    final = publish_alias_batch(baseline, results, stages, batch, classified)
    by_id = {p.proposal_id: p for p in final}
    assert by_id[update.proposal_id].disposition == "saved"
    assert PARTIAL_VERIFICATION in by_id[update.proposal_id].qualifications
    assert by_id[rejected.proposal_id].reason == "execution_warning_in_guidance"
    assert by_id[rejected.proposal_id].markdown == rejected.markdown
    assert PARTIAL_VERIFICATION in by_id[rejected.proposal_id].qualifications
    receipt = read_outcome(results)
    for for_summary in (False, True):
        report = render_learning(receipt, for_summary=for_summary)
        assert rejected.markdown in report
        assert report.splitlines().count(PARTIAL_VERIFICATION) == 1
        assert f"{update.markdown}\n\n{PARTIAL_VERIFICATION}" in report
    assert Path(update.intended_path).read_bytes() == baseline.root_file.data.replace(
        b"Keep one backup.", b"Keep two backups."
    )


@pytest.mark.parametrize("reverse", [False, True])
def test_replacement_cannot_reuse_a_rule_another_update_removes(tmp_path, reverse):
    smoke = "- Run smoke tests."
    integration = "- Run integration tests."
    performance = "- Run performance tests."
    root, topic = save_release_rule(tmp_path, integration)
    asyncio.run(save_initial(tmp_path, smoke))
    before = root.read_bytes()
    baseline = capture_snapshot(tmp_path)
    results, _, outcome = retained_run(tmp_path, baseline, "replace")
    item = authority(
        tmp_path,
        replacement_decision(smoke, integration)
        + "\n"
        + replacement_decision(integration, performance),
    )
    first = replacement(baseline, outcome, item, smoke, integration).proposals[0]
    second = replacement(
        baseline, outcome, item, integration, performance, topic.name
    ).proposals[0]
    second = second.model_copy(update={"proposal_id": "b" * 64})
    proposals = (second, first) if reverse else (first, second)
    batch = outcome.model_copy(update={"proposals": proposals})

    prepared = prepare_publication(baseline, batch).outcome
    saved = asyncio.run(save_lessons(baseline, prepared, results))

    by_file = {p.target.path: p for p in saved.proposals}
    assert by_file[root.name].reason == "replacement_would_duplicate_rule"
    assert root.read_bytes() == before
    assert by_file[topic.name].disposition == "saved"
    assert performance in topic.read_text()
    assert integration not in topic.read_text()


def test_owned_update_accepts_a_natural_decision_with_reworded_scope(tmp_path):
    original = "- For staging only, retain one backup."
    proposed = "- Keep two backups when deploying to staging."
    _, initial = asyncio.run(save_initial(tmp_path, original))
    path = Path(initial.proposals[0].intended_path)
    before = path.read_bytes()
    baseline = capture_snapshot(tmp_path)
    results, _, outcome = retained_run(tmp_path, baseline, "next")
    item = authority(
        tmp_path,
        "## Adopted policy\n\n- Staging deployments now require two backups instead of one.",
    )
    update = replacement(baseline, outcome, item, original, proposed)
    prepared = prepare_publication(baseline, update).outcome
    saved = asyncio.run(save_lessons(baseline, prepared, results))

    assert saved.counts()["updated_count"] == 1
    assert path.read_bytes() == before.replace(original.encode(), proposed.encode())


def test_exact_owned_update_preserves_surrounding_bytes_and_records_proofs(tmp_path):
    async def scenario():
        _, initial = await save_initial(tmp_path)
        path = Path(initial.proposals[0].intended_path)
        path.write_bytes(path.read_bytes() + b"\n- Keep this rule.\n")
        baseline = capture_snapshot(tmp_path)
        results, stages, outcome = retained_run(tmp_path, baseline, "next")
        updated = replacement(baseline, outcome)
        assert updated.proposals[0].permission_id is not None
        prepared = prepare_publication(baseline, updated).outcome
        assert prepared.writes
        pending = prepare_delivery(
            stages, results, prepared, Console(file=io.StringIO())
        )
        assert read_outcome(results).writes == pending.writes
        summary = Path(pending.summary_path).read_text()
        assert "Action: replace the bullet" in summary
        assert initial.proposals[0].markdown in summary
        assert updated.proposals[0].markdown in summary
        saved = await save_lessons(baseline, pending, results)
        assert saved.counts()["updated_count"] == 1
        assert saved.counts()["added_count"] == 0
        assert path.read_bytes().endswith(b"\n- Keep this rule.\n")
        assert "Keep the fallback" in path.read_text()
        assert read_journal(results).operations[0].stage == "update"

    asyncio.run(scenario())


def test_unsaved_replacement_labels_the_original_line_after_an_earlier_update(tmp_path):
    _, initial = asyncio.run(save_initial(tmp_path))
    root = Path(initial.proposals[0].intended_path)
    root.write_bytes(root.read_bytes() + b"- Require one signature.\n")
    baseline = capture_snapshot(tmp_path)
    results, _, outcome = retained_run(tmp_path, baseline, "mixed")
    manual = replacement(
        baseline,
        outcome,
        target_body="Require one signature.",
        markdown="- Require two signatures.",
    ).proposals[0]
    update = replacement(
        baseline, outcome, markdown="- Use two checks.\n  Wait for both."
    ).proposals[0]
    manual = manual.model_copy(update={"proposal_id": "b" * 64})
    batch = outcome.model_copy(update={"proposals": (update, manual)})

    prepared = prepare_publication(baseline, batch).outcome
    saved = asyncio.run(save_lessons(baseline, prepared, results))

    assert [p.disposition for p in saved.proposals] == ["saved", "unsaved"]
    target = manual.target
    current_line = root.read_text().splitlines().index(target.markdown) + 1
    assert current_line == target.line + 1
    report = render_learning(saved)
    location = f"{root.name} (line {target.line})"
    assert f"At extraction, the original bullet was in {location}" in report
    assert target.markdown in report


@pytest.mark.parametrize("fits", [True, False])
def test_replacement_respects_markdown_line_budget(tmp_path, fits):
    from crewplane.core.memory.markdown import MAX_MARKDOWN_LINES

    _, initial = asyncio.run(save_initial(tmp_path))
    path = Path(initial.proposals[0].intended_path)
    original = path.read_bytes()
    padding = MAX_MARKDOWN_LINES - 1 - int(fits) - original.count(b"\n")
    before = b"\n" * padding + original
    path.write_bytes(before)
    baseline = capture_snapshot(tmp_path)
    results, _, outcome = retained_run(tmp_path, baseline, "replace")
    rule = "- Run two checks.\n  Keep the existing fallback."
    pending = replacement(baseline, outcome, markdown=rule)
    prepared = prepare_publication(baseline, pending).outcome
    saved = asyncio.run(save_lessons(baseline, prepared, results))

    (proposal,) = saved.proposals
    if fits:
        assert proposal.disposition == "saved"
        assert rule.encode() in path.read_bytes()
    else:
        assert (proposal.disposition, proposal.reason) == ("unsaved", "capacity_limit")
        assert path.read_bytes() == before
        assert "capacity limit" in render_learning(saved)


def test_historical_section_fingerprint_cannot_change_current_permission(tmp_path):
    results, _ = asyncio.run(save_initial(tmp_path))
    snapshot = capture_snapshot(tmp_path)
    assert current_permissions(snapshot)
    journal = results / JOURNAL
    payload = json.loads(journal.read_bytes())
    fingerprints = payload["operations"][0]["section_digests"]
    (proposal_id,) = fingerprints
    fingerprints[proposal_id] = "f" * 64
    journal.write_text(json.dumps(payload), encoding="utf-8")

    assert current_permissions(snapshot)


@pytest.mark.parametrize("unreadable_first", [True, False])
def test_unreadable_run_cannot_revive_restored_ownership(
    tmp_path, monkeypatch, unreadable_first
):
    initial, saved = asyncio.run(save_initial(tmp_path))
    path = Path(saved.proposals[0].intended_path)
    old_rule = saved.proposals[0].markdown
    unreadable = initial.parent / "extractor"
    unreadable.mkdir()
    stat = Path.stat
    iterdir = Path.iterdir

    def deny_history_read(entry, *args, **kwargs):
        if entry.parent == unreadable:
            raise PermissionError
        return stat(entry, *args, **kwargs)

    def ordered_entries(directory):
        entries = iterdir(directory)
        if directory != initial.parent:
            return entries
        return iter(
            sorted(entries, key=lambda p: p == unreadable, reverse=unreadable_first)
        )

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", deny_history_read)
        patch.setattr(Path, "iterdir", ordered_entries)
        assert current_permissions(capture_snapshot(tmp_path))
        path.write_bytes(b"# Project memory\n")
        asyncio.run(save_initial(tmp_path, key="later"))

    restored = path.read_bytes() + f"\n{old_rule}\n".encode()
    path.write_bytes(restored)
    baseline = capture_snapshot(tmp_path)
    results, _, outcome = retained_run(tmp_path, baseline, "replace")
    pending = replacement(baseline, outcome)
    result = asyncio.run(save_lessons(baseline, pending, results))

    assert result.proposals[0].reason == "replacement_permission_unavailable"
    assert path.read_bytes() == restored
    (remaining,) = current_permissions(baseline)
    assert remaining == baseline.lesson_matcher.sections[0].identity


@pytest.mark.parametrize("change", ["delete-file", "edit-bullet"])
def test_save_retires_ownership_of_manually_restored_bullets(tmp_path, change):
    path = initialize_memory(tmp_path)
    old_rule = "Run one staging check."
    save_topic(tmp_path, "initial", "Staging", old_rule)
    if change == "delete-file":
        path.unlink()
    else:
        path.write_bytes(b"# Project memory\n\n- Schedule a maintenance window.\n")
    save_topic(tmp_path, "later", "Production", "Verify production imports.")
    restored = path.read_bytes() + f"\n- {old_rule}\n".encode()
    path.write_bytes(restored)

    baseline = capture_snapshot(tmp_path)
    results, _, outcome = retained_run(tmp_path, baseline, "replace")
    pending = replacement(baseline, outcome, target_body=old_rule)
    saved = asyncio.run(save_lessons(baseline, pending, results))

    assert saved.proposals[0].reason == "replacement_permission_unavailable"
    assert path.read_bytes() == restored
    (remaining,) = current_permissions(baseline)
    assert remaining == next(
        s.identity
        for s in baseline.lesson_matcher.sections
        if "Verify production imports." in s.markdown
    )


@pytest.mark.parametrize("missing", [None, RECEIPT])
@pytest.mark.parametrize("blocked_update", [True, False], ids=["blocked", "empty"])
def test_observed_edit_retires_ownership_without_a_markdown_write(
    tmp_path, blocked_update, missing
):
    old = "- Keep one staging backup."
    edited = "- Keep four staging backups."
    _, initial = asyncio.run(save_initial(tmp_path, old))
    path = Path(initial.proposals[0].intended_path)
    original = path.read_bytes()
    manual = original.replace(old.encode(), edited.encode())
    path.write_bytes(manual)

    baseline = capture_snapshot(tmp_path)
    results, stages, outcome = retained_run(tmp_path, baseline, "observe")
    if blocked_update:
        outcome = replacement(
            baseline,
            outcome,
            target_body=edited,
            markdown="- Keep three staging backups.",
        )
        assert outcome.proposals[0].reason == "replacement_permission_unavailable"
    else:
        outcome = outcome.model_copy(update={"proposals": ()})
    console = Console(file=io.StringIO())
    prepared = prepare_delivery(stages, results, outcome, console)
    observed = asyncio.run(save_lessons(baseline, prepared, results))
    final = finalize_delivery(stages, results, observed, console)
    assert final.proposals == outcome.proposals
    assert not final.writes
    assert path.read_bytes() == manual
    assert not (results / JOURNAL).exists()
    assert not Permissions.read(baseline).entries

    if missing:
        (results / missing).unlink()
    path.write_bytes(original)
    restored = capture_snapshot(tmp_path)
    results, _, outcome = retained_run(tmp_path, restored, "replace")
    update = replacement(
        restored, outcome, target_body=old, markdown="- Keep two staging backups."
    )
    saved = asyncio.run(save_lessons(restored, update, results))

    assert saved.proposals[0].reason == "replacement_permission_unavailable"
    assert path.read_bytes() == original
    assert not (results / JOURNAL).exists()


@pytest.mark.parametrize("case", ["unpaired", "disabled", "observed"])
def test_retirement_requires_an_enabled_pass_and_a_paired_observation(tmp_path, case):
    _, initial = asyncio.run(save_initial(tmp_path))
    path = Path(initial.proposals[0].intended_path)
    original = path.read_bytes()
    path.write_bytes(b"# Project memory\n")
    observation = PermissionObservation.capture(tmp_path)
    baseline = observation.snapshot
    results, _, outcome = retained_run(tmp_path, baseline, "observe")
    empty = outcome.model_copy(update={"proposals": ()})
    if case != "disabled":
        path.write_bytes(original)
    losses = frozenset() if case == "unpaired" else observation.lost_issuance_ids

    observed = asyncio.run(
        save_lessons(baseline, empty, results, lambda: case != "disabled", losses)
    )

    assert observed.permission_issue is None
    assert len(Permissions.read(baseline).entries) == int(case != "observed")
    assert not (results / JOURNAL).exists()


def test_revocation_is_independent_of_journal_availability(tmp_path):
    _, initial = asyncio.run(save_initial(tmp_path))
    path = Path(initial.proposals[0].intended_path)
    original = path.read_bytes()
    path.write_bytes(b"# Project memory\n")
    baseline = capture_snapshot(tmp_path)
    results, stages, outcome = retained_run(tmp_path, baseline, "observe")
    empty = outcome.model_copy(update={"proposals": ()})
    console = Console(file=io.StringIO())
    prepared = prepare_delivery(stages, results, empty, console)
    (results / JOURNAL).mkdir()

    observed = asyncio.run(save_lessons(baseline, prepared, results))
    final = finalize_delivery(stages, results, observed, console)
    path.write_bytes(original)

    assert final.permission_issue is None
    assert not current_permissions(capture_snapshot(tmp_path))


@pytest.mark.parametrize("missing", [JOURNAL, RECEIPT])
def test_root_save_retires_an_absent_topic_rule_with_one_record_lost(tmp_path, missing):
    _, topic = save_release_rule(tmp_path, "- Run smoke tests.")
    original = topic.read_bytes()
    (owner,) = current_permissions(capture_snapshot(tmp_path)).values()
    assert owner.path == topic.name

    topic.write_bytes(b"# Release\n\n- Run integration tests.\n")
    later, _ = asyncio.run(save_initial(tmp_path, "- Verify imports.", key="later"))
    (later / missing).unlink()
    topic.write_bytes(original)

    (live,) = current_permissions(capture_snapshot(tmp_path)).values()
    assert live.path == "MEMORY.md"


@pytest.mark.parametrize("recreate", [True, False], ids=["new-file", "same-text"])
def test_save_supersedes_older_grants_after_an_intermediate_run_is_archived(
    tmp_path, recreate
):
    path = initialize_memory(tmp_path)
    rule = "Run smoke tests."
    save_topic(tmp_path, "original", "Release", rule)
    (original,) = current_permissions(capture_snapshot(tmp_path)).values()
    path.unlink()
    middle, _ = save_topic(tmp_path, "middle", "Release", "Verify imports.")

    if recreate:
        path.unlink()
        save_topic(tmp_path, "later", "Release", "Check replicas.")
        path.write_bytes(path.read_bytes() + f"\n- {rule}\n".encode())
    else:
        later, _ = save_topic(tmp_path, "later", "Release", rule)
        (later / RECEIPT).unlink()
    middle.rename(tmp_path / "archived")

    assert original not in current_permissions(capture_snapshot(tmp_path)).values()


def save_committed_rule(tmp_path, git, rule):
    git(tmp_path, "init", "--initial-branch=main")
    _, saved = asyncio.run(save_initial(tmp_path, rule))
    path = Path(saved.proposals[0].intended_path)
    git(tmp_path, "add", str(path))
    git(tmp_path, "commit", "-m", "Original policy")
    baseline = capture_snapshot(tmp_path)
    assert current_permissions(baseline)
    return path, baseline


@pytest.mark.race
@pytest.mark.parametrize("pending", [False, True], ids=["empty", "pending"])
def test_named_branch_commit_during_extraction_retires_edited_rule(
    tmp_path, isolated_git, pending
):
    git = isolated_git.run_text
    rule = "- Limit payment retries to two attempts."
    path, baseline = save_committed_rule(tmp_path, git, rule)
    original = path.read_bytes()
    results, stages, outcome = retained_run(tmp_path, baseline, "observe")
    if not pending:
        outcome = outcome.model_copy(update={"proposals": ()})

    manual = original.replace(b"two attempts", b"four attempts")
    path.write_bytes(manual)
    git(tmp_path, "commit", "-am", "Manual policy change")
    console = Console(file=io.StringIO())
    result = asyncio.run(
        publish_learning_outcome(
            tmp_path, stages, results, outcome, baseline, console, None
        )
    )

    assert read_outcome(results) == result
    if pending:
        assert result.proposals[0].reason == "source_changed"
    else:
        assert not result.proposals
    assert path.read_bytes() == manual
    assert not (results / JOURNAL).exists()
    assert not Permissions.read(capture_snapshot(tmp_path)).entries
    assert_restored_topic_blocked(tmp_path, path, original, rule)


@pytest.mark.race
def test_commit_without_edits_blocks_stale_replacement_but_keeps_grant(
    tmp_path, isolated_git
):
    git = isolated_git.run_text
    rule = "- Keep one backup."
    path, baseline = save_committed_rule(tmp_path, git, rule)
    (grant,) = current_permissions(baseline).values()
    results, _, batch = retained_run(tmp_path, baseline, "replace")
    pending = replacement(baseline, batch, target_body=rule)
    assert pending.proposals[0].permission_id == grant.issuance_id

    git(tmp_path, "commit", "--allow-empty", "-m", "Unrelated change")
    blocked = asyncio.run(save_lessons(baseline, pending, results))

    assert blocked.proposals[0].reason == "source_changed"
    assert path.read_bytes() == baseline.root_file.data
    assert not (results / JOURNAL).exists()
    assert Permissions.read(capture_snapshot(tmp_path)).entries == (grant,)


@pytest.mark.race
def test_committed_edit_seen_by_write_guard_survives_restoration_before_unlock(
    tmp_path, isolated_git, monkeypatch
):
    git = isolated_git.run_text
    path, baseline = save_committed_rule(tmp_path, git, "- Keep one backup.")
    original = path.read_bytes()
    results, _, batch = retained_run(tmp_path, baseline, "append")
    write = publication_io.guarded_write_bytes

    def commit_before_guard(fd, name, data, replace, guard):
        path.write_bytes(original.replace(b"one backup", b"two backups"))
        git(tmp_path, "commit", "-am", "Manual policy change")
        try:
            write(fd, name, data, replace, guard)
        finally:
            path.write_bytes(original)

    monkeypatch.setattr(publication_io, "guarded_write_bytes", commit_before_guard)
    blocked = asyncio.run(save_lessons(baseline, batch, results))
    assert blocked.proposals[0].reason == "source_changed"
    assert not blocked.permission_retirement_failed
    assert not Permissions.read(capture_snapshot(tmp_path)).entries


def test_another_branch_cannot_grant_ownership_of_a_manual_rule(tmp_path, isolated_git):
    git = isolated_git.run_text
    git(tmp_path, "init", "--initial-branch=main")
    path = initialize_memory(tmp_path)
    rule = "- Require one reviewer on the release branch."
    manual = f"# Project memory\n\n- Keep release notes.\n{rule}\n".encode()
    path.write_bytes(manual)
    git(tmp_path, "add", str(path))
    git(tmp_path, "commit", "-m", "Manual release policy")

    git(tmp_path, "checkout", "-b", "learned")
    path.write_bytes(b"# Project memory\n")
    asyncio.run(save_initial(tmp_path, rule))
    git(tmp_path, "commit", "-am", "Learned release policy")
    learned = capture_snapshot(tmp_path)
    (section,) = section_markdown(learned.root_path, learned.root_file.data)
    assert section.identity in current_permissions(learned)

    git(tmp_path, "checkout", "main")
    baseline = capture_snapshot(tmp_path)
    results, _, outcome = retained_run(tmp_path, baseline, "next")
    updated = replacement(baseline, outcome, target_body=rule)
    prepared = prepare_publication(baseline, updated).outcome
    saved = asyncio.run(save_lessons(baseline, prepared, results))
    assert saved.proposals[0].reason == "replacement_permission_unavailable"
    assert path.read_bytes() == manual


def test_detached_ownership_requires_the_same_commit(tmp_path, isolated_git):
    git = isolated_git.run_text
    git(tmp_path, "init", "--initial-branch=main")
    git(tmp_path, "commit", "--allow-empty", "-m", "Baseline")
    git(tmp_path, "checkout", "--detach")
    asyncio.run(save_initial(tmp_path))
    baseline = capture_snapshot(tmp_path)
    (section,) = section_markdown(baseline.root_path, baseline.root_file.data)
    assert section.identity in current_permissions(baseline)

    git(tmp_path, "commit", "--allow-empty", "-m", "Next commit")
    assert section.identity not in current_permissions(capture_snapshot(tmp_path))


def test_update_leaves_original_when_the_replacement_escapes_its_bullet(tmp_path):
    async def scenario():
        _, initial = await save_initial(tmp_path)
        path = Path(initial.proposals[0].intended_path)
        original = path.read_bytes()
        baseline = capture_snapshot(tmp_path)
        results, stages, outcome = retained_run(tmp_path, baseline, "replace")
        updated = replacement(
            baseline,
            outcome,
            markdown="-   Use two checks.\n\n  Only after taking a backup.",
        )
        prepared = prepare_publication(baseline, updated).outcome
        pending = prepare_delivery(
            stages, results, prepared, Console(file=io.StringIO())
        )

        saved = await save_lessons(baseline, pending, results)

        assert saved.proposals[0].disposition == "unsaved"
        assert "Only after taking a backup." in Path(pending.summary_path).read_text()
        assert path.read_bytes() == original

    asyncio.run(scenario())


@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("new_id", ["rollback", "other"])
@pytest.mark.parametrize("heading", [False, True])
def test_append_preserves_linked_html_anchor(tmp_path, mixed, new_id, heading):
    asyncio.run(save_initial(tmp_path))
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    original = root.read_bytes() + b'\n- Undo <a name="rollback"></a> changes.\n'
    root.write_bytes(original)
    root.with_name("guide.md").write_bytes(b"- [Undo](MEMORY.md#rollback).\n")
    baseline = capture_snapshot(tmp_path)
    results, _, batch = retained_run(tmp_path, baseline, "append")
    markup = (
        f"\n\n  ### {new_id.title()}"
        if heading
        else f' <span id="{new_id}">here</span>.'
    )
    lesson = "- Inspect logs." + markup
    addition = batch.proposals[0].model_copy(
        update={"proposal_id": "e" * 64, "markdown": lesson}
    )
    updates = replacement(baseline, batch).proposals if mixed else ()
    pending = batch.model_copy(update={"proposals": (*updates, addition)})

    final = asyncio.run(save_lessons(baseline, pending, results))

    if mixed:
        assert final.proposals[0].disposition == "saved"
        assert updates[0].markdown.encode() in root.read_bytes()
    if new_id == "rollback":
        assert final.proposals[-1].reason == "missing_or_unsafe_link_target"
        assert lesson.encode() not in root.read_bytes()
        if not mixed:
            assert root.read_bytes() == original
    else:
        assert final.proposals[-1].disposition == "saved"
        assert lesson.encode() in root.read_bytes()


@pytest.mark.parametrize("heading", [True, False])
@pytest.mark.parametrize(
    "route, internal",
    [
        ("WORK/project", True),
        ("WORK/PROJECT", True),
        ("WORK/project", False),
        ("WORK%2Fproject", False),
    ],
)
def test_checkout_parent_alias_protects_lessons(
    tmp_path, monkeypatch, heading, route, internal
):
    project = tmp_path / "work/project"
    project.mkdir(parents=True)
    if route.startswith("WORK/"):
        write_memory_directory_variant(project.parent, monkeypatch, internal)
        if route.endswith("/PROJECT"):
            write_memory_directory_variant(project, monkeypatch, True)
        if not internal:
            other = tmp_path / route
            other.mkdir()
            initialize_memory(other)
    root = initialize_memory(project)
    root.with_name("checks.md").write_bytes(b"# Rollback\n")
    rule = (
        "- Check logs.\n\n  ### Rollback\n\n  Restore the backup."
        if heading
        else "- Read [policy](checks.md#rollback)."
    )
    asyncio.run(save_initial(project, rule))
    original = root.read_bytes()
    directory = f"../../../../{route}/.crewplane/memory"
    target = root.name if heading else "checks.md"
    root.with_name("guide.md").write_bytes(
        f"- Read [policy]({directory}/{target}#rollback).\n".encode()
    )
    snapshot = capture_snapshot(project)
    results, _, batch = retained_run(project, snapshot, "replace")
    pending = replacement(snapshot, batch, target_body=rule)

    final = asyncio.run(save_lessons(snapshot, pending, results))

    if internal:
        expected = (
            "missing_or_unsafe_link_target" if heading else "multiple_live_copies"
        )
        assert final.proposals[0].reason == expected
        assert root.read_bytes() == original
    else:
        assert final.proposals[0].disposition == "saved"


@pytest.mark.parametrize(
    "name, checkout",
    [
        ("a+b", "a+b"),
        ("a+b", "A+B"),
        ("a+b", "A%2BB"),
        ("café", "CAF%C3%89"),
        ("café", "CAFE%CC%81"),
    ],
)
def test_checkout_alias_cannot_hide_equivalent_copy(
    tmp_path, monkeypatch, name, checkout
):
    project = tmp_path / name
    project.mkdir()
    if checkout != project.name:
        write_memory_directory_variant(project, monkeypatch, True, unquote(checkout))
    root = initialize_memory(project)
    root.with_name("checks.md").write_bytes(b"# Rollback\n")
    rule = "- Read [policy](checks.md#rollback)."
    asyncio.run(save_initial(project, rule))
    original = root.read_bytes()
    root.with_name("guide.md").write_bytes(
        f"- Read [policy](../../../{checkout}/.crewplane/memory/checks.md#rollback).\n".encode()
    )
    snapshot = capture_snapshot(project)
    results, _, batch = retained_run(project, snapshot, "replace")
    pending = replacement(snapshot, batch, target_body=rule)

    final = asyncio.run(save_lessons(snapshot, pending, results))

    assert final.proposals[0].reason == "multiple_live_copies"
    assert root.read_bytes() == original


@pytest.mark.parametrize(
    "name, directory, internal",
    [
        ("a+b", "a+b/.crewplane", True),
        ("a+b", "a%2Bb/.crewplane", True),
        ("a+b", "A+B/.crewplane", True),
        ("a+b", "A%2BB/.crewplane", True),
        ("a+b", "A+B/.crewplane", False),
        ("a+b", "other+checkout/.crewplane", False),
        ("a+b", "a+b%2F.crewplane", False),
        ("café", "CAF%C3%89/.crewplane", True),
        ("café", "CAFE%CC%81/.crewplane", True),
        ("café", "CAF%C3%89/.crewplane", False),
        ("café", "CAF%C3%89%2F.crewplane", False),
    ],
)
def test_checkout_alias_incoming_heading_link(
    tmp_path, monkeypatch, name, directory, internal
):
    project = tmp_path / name
    project.mkdir()
    variant = unquote(directory.partition("/")[0])
    if variant != name and "/" not in variant:
        write_memory_directory_variant(project, monkeypatch, internal, variant)
        if not internal:
            initialize_memory(tmp_path / variant)
    rule = "- Check logs.\n\n  ### Rollback\n\n  Restore the backup."
    _, initial = asyncio.run(save_initial(project, rule))
    root = Path(initial.proposals[0].intended_path)
    original = root.read_bytes()
    root.with_name("guide.md").write_bytes(
        f"- [Undo](../../../{directory}/memory/MEMORY.md#rollback).\n".encode()
    )
    snapshot = capture_snapshot(project)
    results, _, batch = retained_run(project, snapshot, "replace")
    pending = replacement(snapshot, batch, target_body=rule)

    final = asyncio.run(save_lessons(snapshot, pending, results))

    if internal:
        assert final.proposals[0].reason == "missing_or_unsafe_link_target"
        assert root.read_bytes() == original
    else:
        assert final.proposals[0].disposition == "saved"
        assert b"### Rollback" not in root.read_bytes()


@pytest.mark.parametrize("alias", [True, False])
def test_incoming_heading_link_through_memory_directory_variant(
    tmp_path, monkeypatch, alias
):
    rule = "- Check logs.\n\n  ### Rollback\n\n  Restore the backup."
    _, initial = asyncio.run(save_initial(tmp_path, rule))
    root = Path(initial.proposals[0].intended_path)
    original = root.read_bytes()
    write_memory_directory_variant(root.parent, monkeypatch, alias)
    if not alias:
        (root.parent.with_name("MEMORY") / root.name).write_bytes(original)
    root.with_name("guide.md").write_bytes(b"- [Undo](../MEMORY/MEMORY.md#rollback).\n")
    snapshot = capture_snapshot(tmp_path)
    results, _, batch = retained_run(tmp_path, snapshot, "replace")
    pending = replacement(snapshot, batch, target_body=rule)

    final = asyncio.run(save_lessons(snapshot, pending, results))

    assert (root.read_bytes() == original) == alias
    if alias:
        assert final.proposals[0].reason == "missing_or_unsafe_link_target"
    else:
        assert final.proposals[0].disposition == "saved"


@pytest.mark.parametrize(
    "existing, headings, fragment",
    [
        ("### Rollback", 0, "rollback"),
        ('<span id="rollback">Undo</span>', 0, "rollback"),
        ('<a name="rollback"></a>', 0, "rollback"),
        ('<span id="rollback">Undo</span>', 1, "rollback"),
        ('<a name="rollback"></a>', 1, "rollback"),
        ('<span id="rollback-1">Undo</span>', 2, "rollback-1"),
    ],
)
@pytest.mark.parametrize(
    "new_id, linked_file, allowed",
    [
        ("rollback", "MEMORY.md", False),
        ("other", "MEMORY.md", True),
        ("rollback", "../outside/MEMORY.md", True),
    ],
)
def test_replacement_preserves_linked_anchor_in_another_bullet(
    tmp_path, existing, headings, fragment, new_id, linked_file, allowed
):
    rule = "- Inspect the logs."
    _, initial = asyncio.run(save_initial(tmp_path, rule))
    path = Path(initial.proposals[0].intended_path)
    other = f"\n- Restore the backup.\n\n  {existing}\n".encode()
    original = path.read_bytes() + other
    path.write_bytes(original)
    link = f"{linked_file}#{fragment}"
    path.with_name("guide.md").write_bytes(f"- See [undo]({link}).\n".encode())
    baseline = capture_snapshot(tmp_path)
    results, _, outcome = retained_run(tmp_path, baseline, "replace")
    if headings:
        heading = f"\n\n  ### {new_id.title()}\n\n  Restore the backup."
        revised = "- Check the deployment logs." + heading * headings
    else:
        revised = f'- Check the <span id="{new_id}">deployment logs</span>.'
    pending = replacement(baseline, outcome, target_body=rule, markdown=revised)

    saved = asyncio.run(save_lessons(baseline, pending, results))

    if allowed:
        assert saved.proposals[0].disposition == "saved"
        assert path.read_bytes() == original.replace(rule.encode(), revised.encode())
    else:
        assert saved.proposals[0].reason == "missing_or_unsafe_link_target"
        assert path.read_bytes() == original


def test_replacement_cannot_redirect_link_to_second_heading_in_same_bullet(tmp_path):
    remaining = "  ### Rollback!\n\n  Restore the backup."
    rule = "- Use one check.\n\n  ### Rollback\n\n  Undo the deploy.\n\n" + remaining
    _, initial = asyncio.run(save_initial(tmp_path, rule))
    path = Path(initial.proposals[0].intended_path)
    original = path.read_bytes()
    path.with_name("guide.md").write_bytes(
        f"- See [undo]({path.name}#rollback).\n".encode()
    )
    baseline = capture_snapshot(tmp_path)
    results, _, outcome = retained_run(tmp_path, baseline, "replace")
    pending = replacement(
        baseline,
        outcome,
        target_body=rule,
        markdown="- Use two checks.\n\n" + remaining,
    )

    saved = asyncio.run(save_lessons(baseline, pending, results))

    assert saved.proposals[0].disposition == "unsaved"
    assert path.read_bytes() == original


@pytest.mark.parametrize(
    ("fragment", "suffix", "allowed"),
    [
        ("rollback", "", False),
        ("rollback", "\n### Rollback\n", False),
        ("rollback-1", "\n### Rollback\n", False),
        ("stable", "\n### Stable\n", True),
    ],
)
@pytest.mark.parametrize("same_file", [True, False])
@pytest.mark.parametrize(
    "link_template",
    [
        "[the procedure]({}#{})",
        '<a href="{}#{}">the procedure</a>',
        '<a href=" {}#{} ">the procedure</a>',
    ],
)
def test_replacement_preserves_incoming_heading_links(
    tmp_path, fragment, suffix, allowed, same_file, link_template
):
    rule = "- Use one check.\n\n  ### Rollback\n\n  Restore the backup."
    _, initial = asyncio.run(save_initial(tmp_path, rule))
    path = Path(initial.proposals[0].intended_path)
    path.write_bytes(path.read_bytes() + suffix.encode())
    source = path if same_file else path.with_name("guide.md")
    target = "" if same_file else path.name
    link = f"\n- Follow {link_template.format(target, fragment)}.\n".encode()
    source.write_bytes((path.read_bytes() if same_file else b"") + link)
    original = path.read_bytes()
    baseline = capture_snapshot(tmp_path)
    results, _, outcome = retained_run(tmp_path, baseline, "replace")
    pending = replacement(baseline, outcome, target_body=rule)

    saved = asyncio.run(save_lessons(baseline, pending, results))

    if allowed:
        assert saved.proposals[0].disposition == "saved"
        assert b"### Rollback" not in path.read_bytes()
    else:
        assert saved.proposals[0].disposition == "unsaved"
        assert path.read_bytes() == original
    assert source.read_bytes().endswith(link)


@pytest.mark.parametrize("outside_reference", [False, True])
def test_update_preserves_document_reference_bindings(tmp_path, outside_reference):
    async def scenario():
        _, initial = await save_initial(tmp_path)
        path = Path(initial.proposals[0].intended_path)
        paragraph = (
            b"Read [guide] or [stable]." if outside_reference else b"Read [stable]."
        )
        suffix = b"\n" + paragraph + b"\n\n[guide]: original.md\n[stable]: stable.md\n"
        original = path.read_bytes() + suffix
        path.write_bytes(original)
        baseline = capture_snapshot(tmp_path)
        results, stages, outcome = retained_run(tmp_path, baseline, "replace")
        updated = replacement(
            baseline, outcome, markdown="- Use two checks.\n\n  [guide]: revised.md"
        )
        pending = prepare_delivery(
            stages,
            results,
            prepare_publication(baseline, updated).outcome,
            Console(file=io.StringIO()),
        )

        saved = await save_lessons(baseline, pending, results)

        if outside_reference:
            assert saved.proposals[0].disposition == "unsaved"
            assert path.read_bytes() == original
        else:
            assert saved.proposals[0].disposition == "saved"
            assert path.read_bytes().endswith(suffix)

    asyncio.run(scenario())


def test_organized_crlf_update_reports_destination_and_retains_ownership(tmp_path):

    async def scenario():
        _, initial = await save_initial(tmp_path)
        root = Path(initial.proposals[0].intended_path)
        root.write_bytes(root.read_bytes().replace(b"\n", b"\r\n"))
        topic = root.with_name("checks.md")
        topic.write_bytes(b"# Checks\n")
        baseline = capture_snapshot(tmp_path)
        results, stages, outcome = retained_run(tmp_path, baseline, "replace", "Checks")
        updated = replacement(
            baseline, outcome, markdown="- Use two checks.\n  Keep the fallback."
        )
        (proposal,) = updated.proposals

        final = await publish_learning_outcome(
            tmp_path,
            stages,
            results,
            updated,
            baseline,
            Console(file=io.StringIO()),
            None,
        )

        assert final.organization_status == "succeeded"
        assert "Keep the fallback." not in root.read_text()
        assert b"Use two checks.\r\n  Keep the fallback." in topic.read_bytes()
        assert final.proposals[0].actual_paths == (str(topic),)
        assert final.proposals[0].last_confirmed_paths == (str(topic),)
        assert read_outcome(results) == final
        (moved,) = section_markdown(topic.name, topic.read_bytes())
        owner = current_permissions(capture_snapshot(tmp_path)).get(moved.identity)
        assert owner is not None and owner.path == moved.path and owner.replaced

    asyncio.run(scenario())


@pytest.mark.race
@pytest.mark.parametrize("cross_directory", [False, True])
def test_renamed_update_rechecks_link_bindings_and_duplicate_locations(
    tmp_path, monkeypatch, cross_directory
):
    from crewplane.artifacts.memory import writer

    async def scenario():
        _, initial = await save_initial(tmp_path)
        source = Path(initial.proposals[0].intended_path)
        source.write_bytes(
            source.read_bytes()
            + b"\n- Keep this rule.\n\n- Read [the manual](manual.md).\n"
        )
        stationary = source.with_name("stationary.md")
        stationary.write_bytes(b"- Check the signatures.\n")
        directory = source.parent
        if cross_directory:
            directory /= "topics"
            directory.mkdir()
        destination = directory / "policy.md"
        baseline = capture_snapshot(tmp_path)
        results, stages, outcome = retained_run(tmp_path, baseline, "replace")
        updated = replacement(
            baseline, outcome, markdown="- Use two checks. See [runbook](runbook.md)."
        )
        (proposal,) = updated.proposals
        duplicates = tuple(
            outcome.proposals[0].model_copy(
                update={
                    "proposal_id": key * 64,
                    "markdown": markdown,
                    "disposition": "duplicate",
                    "reason": "already_present",
                    "actual_paths": (str(path),),
                }
            )
            for key, markdown, path in (
                ("e", "- Keep this rule.", source),
                ("f", "- Check the signatures.", stationary),
            )
        )
        from crewplane.core.memory.models import digest_payload

        cited = section_markdown(source.name, source.read_bytes())[-1]
        paraphrase = duplicates[0].model_copy(
            update={
                "proposal_id": "d" * 64,
                "markdown": "- Consult the handbook.",
                "comparison": LessonComparison(
                    decision="equivalent", section_ids=(cited.identity,)
                ),
                "equivalent_section_digest": digest_payload(cited.content),
            }
        )
        updated = updated.model_copy(
            update={"proposals": (proposal, *duplicates, paraphrase)}
        )
        write_journal = writer.write_journal

        def rename_after_save(directory, journal):
            write_journal(directory, journal)
            if journal.operations[0].observed:
                source.rename(destination)

        monkeypatch.setattr(writer, "write_journal", rename_after_save)
        final = await publish_learning_outcome(
            tmp_path,
            stages,
            results,
            updated,
            baseline,
            Console(file=io.StringIO()),
            None,
        )

        saved, moved_duplicate, stationary_duplicate, paraphrase = final.proposals
        assert saved.disposition == "saved"
        assert saved.actual_paths == (() if cross_directory else (str(destination),))
        assert moved_duplicate.actual_paths == (str(destination),)
        assert stationary_duplicate.actual_paths == (str(stationary),)
        assert paraphrase.actual_paths == (
            () if cross_directory else (str(destination),)
        )
        assert "Use two checks." in destination.read_text()
        assert read_outcome(results) == final

    asyncio.run(scenario())


def test_deeply_nested_historical_receipt_affects_neither_filing_nor_save(tmp_path):
    from crewplane.artifacts.memory.organizer import organize_lessons
    from crewplane.artifacts.memory.reports import JOURNAL, RECEIPT

    async def scenario():
        results, saved = await save_initial(tmp_path, topic="Checks")
        root = Path(saved.proposals[0].intended_path)
        topic = root.with_name("checks.md")
        topic.write_bytes(b"# Checks\n")
        malformed = results.with_name("malformed")
        malformed.mkdir()
        (malformed / JOURNAL).write_bytes((results / JOURNAL).read_bytes())
        (malformed / RECEIPT).write_bytes(b"[" * 1_000_000 + b"]" * 1_000_000)

        organized = await organize_lessons(tmp_path, results, saved)

        assert organized.organization_status == "succeeded"
        assert organized.proposals[0].disposition == "saved"
        assert organized.proposals[0].actual_paths == (str(topic),)
        assert saved.proposals[0].markdown.encode() in topic.read_bytes()
        assert current_permissions(capture_snapshot(tmp_path))

    asyncio.run(scenario())


@pytest.mark.parametrize("history", ["empty", "no_saves", "saved"])
def test_owned_update_survives_unrelated_run_history(tmp_path, history):

    async def scenario():
        previous, initial = await save_initial(tmp_path)
        console = Console(file=io.StringIO())
        for index in range(3):
            baseline = capture_snapshot(tmp_path)
            results, stages, outcome = retained_run(
                tmp_path, baseline, f"zzz-history-{index}"
            )
            if history == "empty":
                continue
            if history == "no_saves":
                outcome = outcome.model_copy(update={"proposals": ()})
            prepared = prepare_publication(baseline, outcome).outcome
            pending = prepare_delivery(stages, results, prepared, console)
            saved = await save_lessons(baseline, pending, results)
            finalized = finalize_delivery(stages, results, saved, console)
            if history == "saved":
                assert finalized.counts()["added_count"] == 1
                os.utime(results / JOURNAL, ns=(1_000_000_000,) * 2)
            else:
                assert (results / RECEIPT).is_file()
                assert not (results / JOURNAL).exists()
        os.utime(previous / JOURNAL, ns=(2_000_000_000,) * 2)

        baseline = capture_snapshot(tmp_path)
        results, stages, outcome = retained_run(tmp_path, baseline, "next")
        updated = replacement(baseline, outcome)
        prepared = prepare_publication(baseline, updated).outcome
        pending = prepare_delivery(stages, results, prepared, console)
        saved = await save_lessons(baseline, pending, results)
        assert saved.counts()["updated_count"] == 1
        assert saved.counts()["unsaved_count"] == 0
        path = Path(initial.proposals[0].intended_path)
        assert (
            "Use two checks. Keep the fallback on older releases." in path.read_text()
        )

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "change",
    [
        "human_edit",
        "outer_marker_edit",
        "scope_edit",
        "lost_authority",
        "amended_source",
        "joined_spans",
    ],
)
def test_update_requires_both_current_ownership_and_retained_authority(
    tmp_path, change
):
    async def scenario():
        previous, initial = await save_initial(tmp_path)
        path = Path(initial.proposals[0].intended_path)
        if change == "human_edit":
            path.write_bytes(path.read_bytes().replace(b"complete", b"human-edited"))
        elif change == "outer_marker_edit":
            path.write_bytes(
                path.read_bytes().replace(
                    b"- Keep this complete", b"* Keep this complete"
                )
            )
        elif change == "scope_edit":
            path.write_bytes(
                path.read_bytes().replace(
                    b"lesson about initial.", b"lesson about initial. On staging only."
                )
            )
        baseline = capture_snapshot(tmp_path)
        results, _, outcome = retained_run(tmp_path, baseline, "next")
        item = None
        if change == "joined_spans":
            item = authority(
                tmp_path,
                "Decision: use two checks.\n\nIntervening text.\n\nKeep the fallback.",
            )
            second = item.excerpt.index("Keep the fallback.")
            item = item.model_copy(
                update={"quote_spans": ((0, 25), (second, len(item.excerpt)))}
            )
        updated = replacement(baseline, outcome, item)
        if change == "lost_authority":
            Path(updated.proposals[0].evidence[0].source_locator).unlink()
        elif change == "amended_source":
            source = Path(updated.proposals[0].evidence[0].source_locator)
            source.write_bytes(source.read_bytes() + b"\n\nDecision withdrawn.")
        original = path.read_bytes()
        prepared = prepare_publication(baseline, updated).outcome
        saved = await save_lessons(baseline, prepared, results)
        assert saved.proposals[0].disposition == "unsaved"
        assert path.read_bytes() == original

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "scenario",
    [
        "confirmed",
        "existing_match",
        "interrupted_observation",
        "interrupted_missing_receipt",
        "missing_move_receipt",
        "missing_move_journal",
        "restored_save_journal",
    ],
)
def test_later_organizer_move_preserves_only_confirmed_ownership(
    tmp_path, monkeypatch, scenario
):
    from crewplane.artifacts.memory import organizer

    _, older = asyncio.run(
        save_initial(tmp_path, "- Require review.", topic="Reviews", key="older")
    )
    root = Path(older.proposals[0].intended_path)
    root.write_bytes(b"# Project memory\n")
    previous, first = asyncio.run(
        save_initial(tmp_path, "- Require review.", topic="Reviews")
    )
    root.write_bytes(root.read_bytes() + b"\n- Request feedback.\n")
    topic = root.with_name("reviews.md")
    existing_topic = b"# Reviews\n"
    if scenario == "existing_match":
        existing_topic += b"\n- Require review.\n"
    topic.write_bytes(existing_topic)
    snapshot = capture_snapshot(tmp_path)
    results, stages, outcome = retained_run(tmp_path, snapshot, "later")
    console = Console(file=io.StringIO())
    prepared = prepare_delivery(
        stages, results, prepare_publication(snapshot, outcome).outcome, console
    )
    saved = asyncio.run(save_lessons(snapshot, prepared, results))
    write_journal = organizer.write_journal

    def interrupt_removal_observation(directory, journal):
        if any(op.stage == "remove" and op.observed for op in journal.operations):
            raise OSError("Removal completed before the observation could be recorded.")
        write_journal(directory, journal)

    interrupt_observation = scenario.startswith("interrupted")
    with monkeypatch.context() as patch:
        if interrupt_observation:
            patch.setattr(organizer, "write_journal", interrupt_removal_observation)
        moved = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    finalize_delivery(stages, results, moved, console)
    if scenario == "existing_match":
        assert moved.organization_status == "not_needed"
        assert b"- Require review." in root.read_bytes()
        assert topic.read_bytes() == existing_topic
        return
    assert moved.organization_status == "succeeded"
    removal = read_journal(results).operations[-1]
    assert removal.observed is not interrupt_observation
    assert read_outcome(results).organization_status == "succeeded"

    snapshot = capture_snapshot(tmp_path)
    sections = {
        s.markdown: SectionRevision.capture(s)
        for s in section_markdown(topic.name, topic.read_bytes())
    }
    moved_id = sections["- Require review."].section_id
    proof = current_permissions(snapshot).get(moved_id)
    if interrupt_observation:
        assert proof is None
    else:
        assert (
            proof is not None and proof.path == topic.name and proof.topic == "Reviews"
        )
    assert "- Request feedback." not in sections
    manual = next(
        s
        for s in section_markdown(root.name, root.read_bytes())
        if s.markdown == "- Request feedback."
    )
    assert manual.identity not in current_permissions(snapshot)

    if scenario in {"missing_move_receipt", "interrupted_missing_receipt"}:
        (results / RECEIPT).unlink()
    if scenario == "restored_save_journal":
        restored_at = (results / JOURNAL).stat().st_mtime_ns + 2_000_000_000
        os.utime(previous / JOURNAL, ns=(restored_at, restored_at))
    if scenario == "missing_move_journal":
        (results / JOURNAL).unlink()
    if scenario in {
        "interrupted_missing_receipt",
        "missing_move_receipt",
        "missing_move_journal",
        "restored_save_journal",
    }:
        topic.write_bytes(existing_topic)
        proof = None
    root.write_bytes(root.read_bytes() + b"\n- Require review.\n")
    restored = root.read_bytes()
    snapshot = capture_snapshot(tmp_path)
    results, stages, outcome = retained_run(tmp_path, snapshot, "after-move")
    outcome = replacement(
        snapshot,
        outcome,
        target_body="Require review.",
        markdown="- Require two reviews.",
    )
    prepared = prepare_delivery(
        stages, results, prepare_publication(snapshot, outcome).outcome, console
    )
    (blocked,) = asyncio.run(save_lessons(snapshot, prepared, results)).proposals
    assert (blocked.disposition, blocked.reason) == (
        "unsaved",
        "replacement_permission_unavailable",
    )
    assert root.read_bytes() == restored
    assert current_permissions(snapshot).get(moved_id) == proof

    (previous / "memory-learning.json").unlink()
    assert current_permissions(snapshot).get(moved_id) == proof


@pytest.mark.parametrize("update", [False, True], ids=["append", "update"])
def test_paraphrased_duplicate_follows_only_the_verified_rebased_link(tmp_path, update):
    from crewplane.artifacts.memory.organizer import organize_lessons
    from crewplane.artifacts.memory.publication_recovery import reconcile_append

    root = initialize_memory(tmp_path)
    if update:
        asyncio.run(save_initial(tmp_path))
    guide = "- Read [the guide](../../deploy.md) first."
    asyncio.run(save_initial(tmp_path, guide, topic="Deploy", key="prior"))
    original = SectionRevision.capture(
        section_markdown(root.name, root.read_bytes())[-1]
    )
    topic = root.parent / "topics/deploy.md"
    topic.parent.mkdir()
    topic.write_bytes(b"- Keep a release log.\n")
    baseline = capture_snapshot(tmp_path)
    results, _, pending = retained_run(tmp_path, baseline, "later")
    duplicate = pending.proposals[0].model_copy(
        update={
            "proposal_id": "e" * 64,
            "markdown": "- First consult [the guide](../../deploy.md).",
            "comparison": LessonComparison(
                decision="equivalent", section_ids=(original.section_id,)
            ),
            "equivalent_section_digest": original.content_digest,
            "disposition": "duplicate",
            "actual_paths": (str(root),),
        }
    )
    if update:
        pending = replacement(baseline, pending)
    pending = pending.model_copy(update={"proposals": (*pending.proposals, duplicate)})
    saved = asyncio.run(save_lessons(baseline, pending, results))

    report = asyncio.run(organize_lessons(tmp_path, results, saved))

    assert b"[the guide](../../../deploy.md)" in topic.read_bytes()
    assert report.proposals[1].actual_paths == (str(topic),)
    journal = read_journal(results)
    recovered = reconcile_append(pending, tmp_path, journal)
    assert recovered.proposals[1].actual_paths == (str(topic),)
    topic.write_bytes(topic.read_bytes().replace(b"deploy.md", b"other.md"))
    edited = reconcile_append(pending, tmp_path, journal)
    assert not edited.proposals[1].actual_paths


@pytest.mark.parametrize(
    "later_append", [True, False], ids=["root-append", "topic-only"]
)
def test_organization_moves_a_distinct_qualified_lesson_from_another_file(
    tmp_path, later_append
):
    from crewplane.artifacts.memory.organizer import organize_lessons

    async def scenario():
        root = initialize_memory(tmp_path)
        policy = root.with_name("policy.md")
        policy.write_bytes(b"# Policy\n")
        results, first = await save_initial(
            tmp_path, "- Require review.", topic="Policy"
        )
        console = Console(file=io.StringIO())
        moved = await organize_lessons(tmp_path, results, first)
        finalize_delivery(
            Path(first.summary_path).parent.parent, results, moved, console
        )
        assert moved.proposals[0].actual_paths == (str(policy),)

        policy.write_bytes(policy.read_bytes() + b"\n" + b"x" * 28_001 + b"\n")
        destination = root.with_name("checks.md")
        destination.write_bytes(b"# Checks\n")
        if not later_append:
            root.unlink()
        baseline = capture_snapshot(tmp_path)
        results, stages, outcome = retained_run(
            tmp_path, baseline, "qualified", "Checks"
        )
        (section,) = baseline.sections_by_path[policy.name]
        qualified = "- Verify backups. Keep encrypted copies."
        decision = authority(tmp_path, replacement_decision(section.content, qualified))
        update = outcome.proposals[0].model_copy(
            update={
                "operation": "update",
                "target": SectionRevision.capture(section),
                "intended_path": str(policy),
                "markdown": qualified,
                "comparison": LessonComparison(
                    decision="replace",
                    section_ids=(section.identity,),
                    authority_evidence_id=decision.evidence_id,
                    authority_quote=decision.quote,
                ),
                "evidence": (decision.binding(),),
            }
        )
        outcome = bind_permissions(
            baseline, outcome.model_copy(update={"proposals": (update,)})
        )
        prepared = prepare_publication(baseline, outcome).outcome
        pending = prepare_delivery(stages, results, prepared, console)
        saved = await save_lessons(baseline, pending, results)
        assert saved.proposals[0].disposition == "saved"
        finalize_delivery(stages, results, saved, console)

        if later_append:
            results, saved = await save_initial(
                tmp_path, "- Verify backups.", key="root"
            )

        organized = await organize_lessons(tmp_path, results, saved)

        assert organized.organization_status == "succeeded"
        if later_append:
            assert organized.proposals[0].actual_paths == (str(root),)
            assert "- Verify backups.\n" in root.read_text()
        else:
            assert organized.proposals[0].actual_paths == (str(destination),)
            assert not root.exists()
        assert qualified not in policy.read_text()
        assert qualified in destination.read_text()

    asyncio.run(scenario())


def test_overlapping_updates_allow_an_independent_target_in_the_same_file(tmp_path):
    asyncio.run(save_initial(tmp_path))
    baseline = capture_snapshot(tmp_path)
    results, stages, second = retained_run(tmp_path, baseline, "second")
    console = Console(file=io.StringIO())
    prepared = prepare_delivery(
        stages, results, prepare_publication(baseline, second).outcome, console
    )
    finalize_delivery(
        stages, results, asyncio.run(save_lessons(baseline, prepared, results)), console
    )

    baseline = capture_snapshot(tmp_path)
    results, _, batch = retained_run(tmp_path, baseline, "batch")
    original = replacement(baseline, batch).proposals[0]
    other_target = next(
        s
        for s in section_markdown(baseline.root_path, baseline.root_file.data)
        if "lesson about second." in s.markdown
    )
    competing = original.model_copy(
        update={
            "proposal_id": "a" * 64,
            "markdown": "- Run both checks.",
        }
    )
    independent = (
        replacement(
            baseline,
            batch,
            target_body=other_target.markdown,
            markdown="- Require two checks.",
        )
        .proposals[0]
        .model_copy(update={"proposal_id": "c" * 64})
    )
    batch = bind_permissions(
        baseline,
        batch.model_copy(update={"proposals": (original, independent, competing)}),
    )
    prepared = prepare_publication(baseline, batch).outcome
    report = asyncio.run(save_lessons(baseline, prepared, results))
    assert [(p.disposition, p.reason) for p in report.proposals] == [
        ("unsaved", "overlapping_replacement_targets"),
        ("saved", "readback_confirmed"),
        ("unsaved", "overlapping_replacement_targets"),
    ]
    data = Path(independent.intended_path).read_bytes()
    assert b"- Require two checks." in data
    assert b"- Keep this complete lesson about initial." in data


def test_ownership_does_not_depend_on_disposable_index(tmp_path):
    async def scenario():
        await save_initial(tmp_path)
        baseline = capture_snapshot(tmp_path)
        section = next(
            s
            for s in section_markdown(baseline.root_path, baseline.root_file.data)
            if "lesson about initial." in s.markdown
        )
        proof = current_permissions(baseline).get(section.identity)
        assert proof is not None
        cache = tmp_path / ".crewplane/cache/memory.sqlite3"
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(b"stale cache")
        assert current_permissions(baseline).get(section.identity) == proof
        cache.unlink()
        assert current_permissions(baseline).get(section.identity) == proof

    asyncio.run(scenario())


def test_success_zero_and_unknown_failure_are_distinct(tmp_path):
    initialize_memory(tmp_path)
    _, _, outcome = retained_run(tmp_path, capture_snapshot(tmp_path))
    zero = outcome.model_copy(update={"proposals": ()})
    assert "Learning completed. No new lessons." in render_learning(zero)
    failed = zero.model_copy(
        update={
            "extraction_status": "failed",
            "extraction_reason": "The extractor exited with code 2 before producing valid lessons",
        }
    )
    assert failed.counts()["validated_extracted_count"] is None
    assert "0 new" not in render_learning(failed)
    assert "code 2" in render_learning(failed)


def test_pending_summary_is_complete_and_terminal_is_emitted_only_once(tmp_path):
    initialize_memory(tmp_path)
    snapshot = capture_snapshot(tmp_path)
    results, stages, outcome = retained_run(tmp_path, snapshot)
    stream = io.StringIO()
    console = Console(file=stream)
    planned = prepare_publication(snapshot, outcome).outcome
    prepared = prepare_delivery(stages, results, planned, console)
    assert stream.getvalue() == ""
    assert prepared.proposals[0].markdown in Path(prepared.summary_path).read_text()
    final = prepared.model_copy(
        update={
            "proposals": (
                prepared.proposals[0].model_copy(
                    update={"disposition": "unsaved", "reason": "permission_denied"}
                ),
            )
        }
    )
    finalize_delivery(stages, results, final, console)
    assert stream.getvalue().count("## Project memory") == 1
    assert prepared.proposals[0].markdown in stream.getvalue()
    assert "Learning attempt:" not in stream.getvalue()


@pytest.mark.parametrize("lose_proof", [False, True])
def test_update_and_add_share_one_atomic_revision_without_double_counting(
    tmp_path, lose_proof
):
    async def scenario():
        await save_initial(tmp_path)
        baseline = capture_snapshot(tmp_path)
        results, stages, pending = retained_run(tmp_path, baseline, "combined")
        update = replacement(baseline, pending).proposals[0]
        addition = pending.proposals[0].model_copy(
            update={
                "proposal_id": "e" * 64,
                "markdown": "- Keep the observer independent.",
            }
        )
        outcome = pending.model_copy(update={"proposals": (update, addition)})
        prepared = prepare_publication(baseline, outcome).outcome
        assert len(prepared.writes) == 1
        assert prepared.writes[0].proposal_ids == (
            update.proposal_id,
            addition.proposal_id,
        )
        prepared = prepare_delivery(
            stages, results, prepared, Console(file=io.StringIO())
        )
        if lose_proof:
            Path(update.evidence[0].source_locator).unlink()
        saved = await save_lessons(baseline, prepared, results)
        if lose_proof:
            assert [p.reason for p in saved.proposals] == [
                "replacement_proof_or_scope_changed",
                "prepared_file_changed",
            ]
            assert not saved.writes
            assert Path(update.intended_path).read_bytes() == baseline.root_file.data
            return
        assert saved.counts()["added_count"] == saved.counts()["updated_count"] == 1
        assert (
            "Keep the observer independent." in Path(addition.intended_path).read_text()
        )
        assert "Use two checks." in Path(update.intended_path).read_text()

    asyncio.run(scenario())


def save_checks_topic(tmp_path, rule, intro=b"# Checks\n"):
    from crewplane.artifacts.memory.organizer import organize_lessons

    root = initialize_memory(tmp_path)
    topic = root.with_name("checks.md")
    topic.write_bytes(intro)
    results, saved = asyncio.run(save_initial(tmp_path, rule, topic="Checks"))
    organized = asyncio.run(organize_lessons(tmp_path, results, saved))
    stages = Path(saved.summary_path).parent.parent
    finalize_delivery(stages, results, organized, Console(file=io.StringIO()))
    assert organized.proposals[0].actual_paths == (str(topic),)
    return root, topic


def prepare_two_replacements(
    baseline, root_rule, new_root, topic_rule, new_topic, topic_path, reverse
):
    results, _, outcome = retained_run(baseline.project_root, baseline, "mixed")
    item = authority(
        baseline.project_root,
        replacement_decision(root_rule, new_root)
        + "\n"
        + replacement_decision(topic_rule, new_topic),
    )
    root = replacement(baseline, outcome, item, root_rule, new_root).proposals[0]
    topic = (
        replacement(baseline, outcome, item, topic_rule, new_topic, topic_path)
        .proposals[0]
        .model_copy(update={"proposal_id": "e" * 64})
    )
    proposals = (topic, root) if reverse else (root, topic)
    batch = outcome.model_copy(update={"proposals": proposals})
    return results, prepare_publication(baseline, batch).outcome


@pytest.mark.parametrize("action", ["denied", "empty", "saved"])
def test_observed_loss_survives_independent_save(tmp_path, monkeypatch, action):
    from unittest.mock import Mock

    from crewplane.artifacts.memory import writer

    _, saved = asyncio.run(save_initial(tmp_path))
    path = Path(saved.proposals[0].intended_path)
    original = path.read_bytes()
    path.write_bytes(b"# Project memory\n")
    baseline = capture_snapshot(tmp_path)
    results, _, batch = retained_run(tmp_path, baseline, "independent")
    if action == "empty":
        batch = batch.model_copy(update={"proposals": ()})
    with monkeypatch.context() as patch:
        if action == "denied":
            patch.setattr(
                writer, "publish_operation", Mock(side_effect=PermissionError)
            )
        observed = asyncio.run(save_lessons(baseline, batch, results))
    assert observed.counts()["saved_count"] == int(action == "saved")
    if action == "denied":
        assert observed.proposals[0].reason == "permission_denied"
    path.write_bytes(original)
    restored = capture_snapshot(tmp_path)
    results, _, batch = retained_run(tmp_path, restored, "retry")
    blocked = asyncio.run(save_lessons(restored, replacement(restored, batch), results))
    assert blocked.proposals[0].disposition == "unsaved"
    assert path.read_bytes() == original


@pytest.mark.parametrize(
    "peer, blocked",
    [
        ("../memory/checks.md#rollback", True),
        pytest.param("../memory/CHECKS.md#rollback", True, id="topic-alias"),
        pytest.param("../memory/CHECKS.md#rollback", False, id="distinct-topics"),
        pytest.param("../memory/OPS+CHECKS.md#rollback", True, id="topic-plus"),
        pytest.param("../MEMORY/CHECKS.md#rollback", True, id="directory-alias"),
        pytest.param("../MEMORY/CHECKS.md#rollback", False, id="distinct-directory"),
        pytest.param("checks.md#ops%2Bchecks", True, id="encoded-fragment"),
        ("../../.crewplane/memory/checks.md#rollback", True),
        ("../outside/checks.md#rollback", False),
    ],
)
def test_filing_respects_equivalent_link_destinations(
    tmp_path, monkeypatch, peer, blocked
):
    from crewplane.artifacts.memory.organizer import organize_lessons

    root = initialize_memory(tmp_path)
    topic = "ops+checks.md" if "OPS+" in peer else "checks.md"
    if "../MEMORY/" in peer:
        write_memory_directory_variant(root.parent, monkeypatch, blocked)
    if "CHECKS.md" in peer:
        write_topic_case_variants(
            root.with_name(topic), monkeypatch, blocked or "../MEMORY/" in peer
        )
    else:
        root.with_name(topic).write_bytes(b"# Rollback\n")
    destination = root.with_name("release.md")
    destination.write_bytes(b"# Release\n")
    fragment = "ops+checks" if "%2B" in peer else "rollback"
    if fragment == "ops+checks":
        root.with_name(topic).write_bytes(b'<span id="ops+checks">Checks</span>\n')
    rule = f"- Read [policy]({topic}#{fragment})."
    results, saved = asyncio.run(save_initial(tmp_path, rule, topic="Release"))
    human = root.with_name("manual.md")
    copy = f"- Read [policy]({peer}).\n".encode()
    human.write_bytes(copy)

    report = asyncio.run(organize_lessons(tmp_path, results, saved))

    assert report.proposals[0].actual_paths == (str(root if blocked else destination),)
    assert (rule.encode() in root.read_bytes()) == blocked
    assert (rule.encode() in destination.read_bytes()) != blocked
    assert human.read_bytes() == copy


@pytest.mark.parametrize("deny_retirement", [False, True])
@pytest.mark.parametrize(
    "timing",
    [
        "before",
        pytest.param("during", marks=pytest.mark.race),
        pytest.param("restored", marks=pytest.mark.race),
    ],
)
def test_filing_without_move_retires_a_lesson_deleted_after_save(
    tmp_path, monkeypatch, deny_retirement, timing
):
    from unittest.mock import Mock

    from crewplane.artifacts.memory import permissions
    from crewplane.artifacts.memory.organizer import organize_lessons

    rule = "- Verify the lease."
    root, topic = save_checks_topic(tmp_path, rule)
    original = topic.read_bytes()
    results, saved = asyncio.run(save_initial(tmp_path, "- Keep logs.", key="logs"))
    if timing != "during":
        topic.unlink()
    if timing != "before":
        from crewplane.artifacts.memory import organizer

        def edit_before_lock(snapshot):
            if timing == "restored":
                topic.write_bytes(original)
            else:
                topic.unlink()
            return publication_io.writer_lock(snapshot)

        monkeypatch.setattr(organizer, "writer_lock", edit_before_lock)
    if deny_retirement:
        monkeypatch.setattr(
            permissions, "guarded_write_bytes", Mock(side_effect=PermissionError)
        )

    filed = asyncio.run(organize_lessons(tmp_path, results, saved))
    assert filed.counts()["saved_count"] == 1
    assert filed.proposals[0].actual_paths == (str(root),)
    assert filed.permission_retirement_failed is deny_retirement
    assert filed.permission_issue is None
    if deny_retirement:
        console = Console(file=io.StringIO(), width=240)
        summary = Path(filed.summary_path)
        final = finalize_delivery(summary.parent.parent, results, filed, console)
        assert read_outcome(results) == final
        assert final.permission_retirement_failed
        for report in (console.file.getvalue(), summary.read_text()):
            assert "could not retire old permissions" in report
            assert "Markdown write was stopped" not in report
        return
    topic.write_bytes(original)
    restored = capture_snapshot(tmp_path)
    assert {p.path for p in current_permissions(restored).values()} == {root.name}
    results, _, batch = retained_run(tmp_path, restored, "retry")
    pending = replacement(restored, batch, target_body=rule, path=topic.name)
    blocked = asyncio.run(save_lessons(restored, pending, results))
    assert blocked.proposals[0].disposition == "unsaved"
    assert topic.read_bytes() == original


def cancel_filing_from_worker(loop, task):
    from threading import Event

    # A fast worker can finish before the event loop delivers a queued cancellation.
    requested = Event()
    loop.call_soon_threadsafe(task.cancel)
    loop.call_soon_threadsafe(requested.set)
    assert requested.wait(10)


@pytest.mark.race
@pytest.mark.parametrize("state", ["intact", "missing", "restored", "cancel_again"])
def test_cancelled_filing_preflight_retires_only_observed_losses(
    tmp_path, monkeypatch, state
):
    from crewplane.artifacts.memory import organizer

    rule = "- Run smoke tests."
    root, topic = save_release_rule(tmp_path, rule)
    original = topic.read_bytes()
    destination = root.with_name("checks.md")
    destination.write_bytes(b"# Checks\n")
    results, saved = save_topic(tmp_path, "checks", "Checks", "Inspect the logs.")
    before = root.read_bytes()
    journal = read_journal(results)
    if state != "intact":
        topic.unlink()

    async def scenario():
        loop = asyncio.get_running_loop()
        check = organizer.permission_scope

        def cancel_after_observation(*args):
            monkeypatch.setattr(organizer, "permission_scope", check)
            if state == "restored":
                topic.write_bytes(original)
            cancel_filing_from_worker(loop, task)
            return check(*args)

        if state == "cancel_again":
            from contextlib import asynccontextmanager

            from crewplane.artifacts.memory import organizer_cancellation

            @asynccontextmanager
            async def cancel_waiting_for_lock(snapshot):
                waiting = asyncio.Event()
                loop.call_soon(task.cancel)
                loop.call_soon(waiting.set)
                await asyncio.wait_for(waiting.wait(), 10)
                async with publication_io.writer_lock(snapshot) as fd:
                    yield fd

            monkeypatch.setattr(
                organizer_cancellation, "writer_lock", cancel_waiting_for_lock
            )
        monkeypatch.setattr(organizer, "permission_scope", cancel_after_observation)
        task = asyncio.create_task(organizer.organize_lessons(tmp_path, results, saved))
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 10)

    asyncio.run(scenario())

    assert read_journal(results) == journal
    assert root.read_bytes() == before
    assert destination.read_bytes() == b"# Checks\n"
    if state != "intact":
        assert_restored_topic_blocked(tmp_path, topic, original, rule)
    expected = {root.name, topic.name} if state == "intact" else {root.name}
    current = current_permissions(capture_snapshot(tmp_path))
    assert {p.path for p in current.values()} == expected


@pytest.mark.race
@pytest.mark.parametrize(
    "state, deny_final, fail_unlock",
    [
        ("initial_denied", False, False),
        ("worker_error", False, False),
        ("missing", True, False),
        ("worker_error", True, False),
        ("restored", False, False),
        ("restored", True, False),
        ("missing", False, True),
        ("initial_denied", False, True),
        ("restored", True, True),
    ],
)
def test_cancelled_filing_preflight_preserves_failures(
    tmp_path, monkeypatch, state, deny_final, fail_unlock
):
    from contextlib import asynccontextmanager

    from crewplane.artifacts.memory import (
        organizer,
        organizer_cancellation,
        permissions,
    )
    from crewplane.artifacts.memory.permission_session import RetirementFailed
    from crewplane.artifacts.memory.snapshot import SourceChanged

    root, topic = save_checks_topic(tmp_path, "- Verify the lease.")
    results, saved = asyncio.run(save_initial(tmp_path, "- Keep logs.", key="logs"))
    journal = read_journal(results)
    original = topic.read_bytes()
    before = root.read_bytes()
    topic.unlink()
    edited = b"# Edited by hand\n"
    write = permissions.guarded_write_bytes
    worker_error = OSError("Preflight verification failed.")
    unlock_error = OSError("Writer lock release failed.")

    @asynccontextmanager
    async def failing_release(snapshot):
        async with publication_io.writer_lock(snapshot) as fd:
            try:
                yield fd
            finally:
                raise unlock_error

    if fail_unlock:
        monkeypatch.setattr(organizer_cancellation, "writer_lock", failing_release)

    def edit_after_retirement(*args):
        if state == "initial_denied":
            raise PermissionError
        if root.read_bytes() == edited:
            if deny_final:
                raise PermissionError
            return write(*args)
        write(*args)
        root.write_bytes(edited)

    async def scenario():
        loop = asyncio.get_running_loop()
        check = organizer.permission_scope

        def cancel_after_observation(*args):
            monkeypatch.setattr(organizer, "permission_scope", check)
            if state == "restored":
                topic.write_bytes(original)
            cancel_filing_from_worker(loop, task)
            if state == "worker_error":
                raise worker_error
            return check(*args)

        monkeypatch.setattr(organizer, "permission_scope", cancel_after_observation)
        task = asyncio.create_task(organizer.organize_lessons(tmp_path, results, saved))
        with pytest.raises(asyncio.CancelledError) as cancelled:
            await asyncio.wait_for(task, 10)
        return cancelled.value.__cause__

    monkeypatch.setattr(permissions, "guarded_write_bytes", edit_after_retirement)
    cause = asyncio.run(scenario())

    assert read_journal(results) == journal
    remaining = Permissions.read(capture_snapshot(tmp_path)).entries
    if state == "initial_denied":
        assert root.read_bytes() == before
        assert {p.path for p in remaining} == {root.name, topic.name}
    else:
        assert root.read_bytes() == edited
        assert [p.path for p in remaining] == ([root.name] if deny_final else [])

    expected = {
        "initial_denied": [RetirementFailed],
        "worker_error": [OSError],
        "missing": [],
        "restored": [SourceChanged],
    }[state]
    if deny_final:
        expected.append(RetirementFailed)
    if fail_unlock:
        expected.append(OSError)

    if len(expected) == 1:
        failures = (cause,)
    else:
        assert isinstance(cause, ExceptionGroup)
        failures = cause.exceptions
    assert [type(error) for error in failures] == expected
    if fail_unlock:
        assert failures[-1] is unlock_error
    if state == "initial_denied":
        assert isinstance(failures[0].__cause__, PermissionError)
    elif state == "restored":
        assert topic.read_bytes() == original
    elif state == "worker_error":
        assert failures[0] is worker_error


@pytest.mark.race
@pytest.mark.parametrize("change", ["same_branch", "other_branch"])
def test_commit_before_filing_defers_moves_and_respects_permission_scope(
    tmp_path, isolated_git, change
):
    from crewplane.artifacts.memory.organizer import organize_lessons

    git = isolated_git.run_text
    rule = "- Require one checksum."
    path, _ = save_committed_rule(tmp_path, git, rule)
    destination = path.with_name("checks.md")
    destination.write_bytes(b"# Checks\n")
    results, saved = asyncio.run(
        save_initial(tmp_path, "- Keep a log.", "Checks", "log")
    )
    original = path.read_bytes()
    if change == "other_branch":
        git(tmp_path, "checkout", "-b", "other")
    path.write_bytes(original.replace(b"one checksum", b"three checksums"))
    git(tmp_path, "commit", "-am", "Manual policy change")

    filed = asyncio.run(organize_lessons(tmp_path, results, saved))

    assert filed.organization_status == "deferred"
    assert filed.counts()["saved_count"] == 1
    assert destination.read_bytes() == b"# Checks\n"
    assert not filed.permission_retirement_failed
    if change == "other_branch":
        git(tmp_path, "checkout", "main")
    path.write_bytes(original)
    restored = capture_snapshot(tmp_path)
    grants = current_permissions(restored)
    assert len(grants) == (2 if change == "other_branch" else 1)
    if change == "same_branch":
        assert_restored_topic_blocked(tmp_path, path, original, rule)


@pytest.mark.parametrize("rename", [False, True])
def test_deferred_filing_blocks_replacement_after_restoration(tmp_path, rename):
    from crewplane.artifacts.memory.organizer import organize_lessons

    results, saved = asyncio.run(save_initial(tmp_path))
    path = Path(saved.proposals[0].intended_path)
    original = path.read_bytes()
    if rename:
        moved = path.rename(path.with_name("notes.md"))
    else:
        path.unlink()
    report = asyncio.run(organize_lessons(tmp_path, results, saved))
    assert report.organization_status == "deferred"
    assert report.counts()["saved_count"] == 1
    if rename:
        moved.rename(path)
    else:
        path.write_bytes(original)
    restored = capture_snapshot(tmp_path)
    results, _, batch = retained_run(tmp_path, restored, "retry")
    blocked = asyncio.run(save_lessons(restored, replacement(restored, batch), results))
    assert blocked.proposals[0].reason == "replacement_permission_unavailable"
    assert path.read_bytes() == original


@pytest.mark.parametrize(
    "intro",
    [
        b"# Checks\n",
        b"# Payments\n\n<h2>Checks</h2>\n",
        b"# Payments\n\nFor Checks only.\n",
        b"# Payments\n\n<p>For Checks only.</p>\n",
        b"# Payments\n\n> For Checks only.\n",
        b"# Payments\n\n> > For Checks only.\n",
        b"# Payments\n\n> See [policy].\n\n[policy]: Checks.md\n",
    ],
)
def test_changed_topic_context_blocks_replacement(tmp_path, intro):
    rule = "- Verify the lease."
    _, topic = save_checks_topic(tmp_path, rule, intro)
    captured = capture_snapshot(tmp_path)
    (section,) = captured.sections_by_path[topic.name]
    assert section.identity in current_permissions(captured)
    edited = topic.read_bytes().replace(b"Checks", b"Production")
    topic.write_bytes(edited)
    baseline = capture_snapshot(tmp_path)
    results, _, batch = retained_run(tmp_path, baseline, "retry")
    pending = replacement(baseline, batch, target_body=rule, path=topic.name)
    blocked = asyncio.run(save_lessons(baseline, pending, results))
    assert blocked.proposals[0].reason == "replacement_permission_unavailable"
    assert topic.read_bytes() == edited


@pytest.mark.parametrize("stage", ["revoke", "grant"])
@pytest.mark.parametrize("after_rename", [True, False])
def test_permission_failure_keeps_confirmed_bytes_and_independent_entries(
    tmp_path, monkeypatch, stage, after_rename
):
    from crewplane.artifacts.memory import permissions

    _, saved = asyncio.run(save_initial(tmp_path))
    path = Path(saved.proposals[0].intended_path)
    asyncio.run(save_initial(tmp_path, "- Keep logs.", key="logs"))
    baseline = capture_snapshot(tmp_path)
    old, other = baseline.sections_by_path[path.name]
    untouched = current_permissions(baseline)[other.identity]
    results, stages, batch = retained_run(tmp_path, baseline, "change")
    pending = replacement(baseline, batch)
    publish = permissions.guarded_write_bytes
    console = Console(file=io.StringIO())

    def interrupt(fd, name, data, replace, guard):
        granting = len(json.loads(data)["permissions"]) == 2
        affected = granting == (stage == "grant")
        if not affected or after_rename:
            publish(fd, name, data, replace, guard)
        if affected:
            raise OSError("State storage failed")

    monkeypatch.setattr(permissions, "guarded_write_bytes", interrupt)
    final = asyncio.run(
        publish_learning_outcome(
            tmp_path, stages, results, pending, baseline, console, None
        )
    )
    current = capture_snapshot(tmp_path)
    live = current_permissions(current)
    assert live[other.identity] == untouched
    assert read_outcome(results) == final
    assert final.counts()["updated_count"] == int(stage == "grant")
    if stage == "revoke":
        assert final.permission_issue == "revocation_failed"
        assert path.read_bytes() == baseline.root_file.data
        assert (old.identity in live) != after_rename
        note = "could not confirm removal"
    else:
        assert final.permission_issue == (
            "grant_sync_failed" if after_rename else "grant_failed"
        )
        assert pending.proposals[0].markdown.encode() in path.read_bytes()
        assert old.identity not in live
        assert (current.sections_by_path[path.name][0].identity in live) == after_rename
        note = (
            "durability is uncertain"
            if after_rename
            else "could not save new permissions"
        )
    assert (
        note in console.file.getvalue() and note in Path(final.summary_path).read_text()
    )


@pytest.mark.race
@pytest.mark.parametrize("operation", ["append", "replace", "file"])
@pytest.mark.parametrize("unavailable", ["corpus", "permissions"])
def test_restored_grant_after_transient_read_failure(
    tmp_path, monkeypatch, operation, unavailable
):
    from unittest.mock import Mock

    from crewplane.artifacts.memory import permissions, snapshot

    root = initialize_memory(tmp_path)
    destination = root
    if operation == "file":
        destination = root.with_name("checks.md")
        destination.write_bytes(b"# Checks\n")
    if operation == "replace":
        asyncio.run(save_initial(tmp_path))
    baseline = capture_snapshot(tmp_path)
    results, stages, batch = retained_run(
        tmp_path, baseline, "grant", "Checks" if operation == "file" else None
    )
    pending = replacement(baseline, batch) if operation == "replace" else batch
    persist = permissions.guarded_write_bytes
    confirmed = b""

    def fail_after_grant(fd, name, data, replace, guard):
        nonlocal confirmed
        persist(fd, name, data, replace, guard)
        entries = json.loads(data)["permissions"]
        if not any(entry["path"] == destination.name for entry in entries):
            return
        confirmed = destination.read_bytes()
        destination.unlink()
        identify = snapshot.checkout_identity
        read = permissions.read_contained_bytes

        def resume_on_observation(project):
            patch.setattr(snapshot, "checkout_identity", identify)
            if unavailable == "corpus":
                raise snapshot.SourceUnavailable("Transient read failure")
            patch.setattr(permissions, "read_contained_bytes", read)
            return identify(project)

        patch.setattr(snapshot, "checkout_identity", resume_on_observation)
        if unavailable == "permissions":
            patch.setattr(
                permissions, "read_contained_bytes", Mock(side_effect=OSError)
            )
        raise OSError("Permission directory sync failed")

    console = Console(file=io.StringIO())
    with monkeypatch.context() as patch:
        patch.setattr(permissions, "guarded_write_bytes", fail_after_grant)
        report = asyncio.run(
            publish_learning_outcome(
                tmp_path, stages, results, pending, baseline, console, None
            )
        )
    assert read_outcome(results) == report
    (saved,) = report.proposals
    assert saved.disposition == "saved"
    assert saved.actual_paths == ()
    assert saved.last_confirmed_paths == (str(destination),)
    assert saved.markdown.encode() in confirmed

    destination.write_bytes(confirmed)
    restored = capture_snapshot(tmp_path)
    results, stages, batch = retained_run(tmp_path, restored, "fresh")
    update = replacement(
        restored,
        batch,
        target_body=saved.markdown,
        markdown="- Repeat the independent check.",
        path=destination.name,
    )
    blocked = asyncio.run(
        publish_learning_outcome(
            tmp_path, stages, results, update, restored, console, None
        )
    )
    assert destination.read_bytes() == confirmed
    assert blocked.proposals[0].reason == "replacement_permission_unavailable"
    assert not Permissions.read(restored).entries
    assert report.permission_issue == "grant_sync_failed"
    assert not report.permission_retirement_failed


@pytest.mark.race
@pytest.mark.parametrize("failure", ["unreadable", "unexpected"])
@pytest.mark.parametrize("filing", [False, True])
def test_unconfirmed_grant_stops_publication_without_rewriting_unknown_state(
    tmp_path, monkeypatch, failure, filing
):
    from unittest.mock import Mock

    from crewplane.artifacts.memory import permissions

    if filing:
        destination = initialize_memory(tmp_path).with_name("checks.md")
        destination.write_bytes(b"# Checks\n")
        baseline = capture_snapshot(tmp_path)
        results, stages, batch = retained_run(tmp_path, baseline, "grant", "Checks")
    else:
        root, baseline, results, stages, batch = prepare_three_replacements(
            tmp_path, monkeypatch
        )[:5]
        destination = root.with_name("a.md")
    state = tmp_path / ".crewplane/memory-state/permissions.json"
    persist = permissions.guarded_write_bytes
    observed = b""

    def fail_verification(fd, name, data, replace, guard):
        nonlocal observed
        persist(fd, name, data, replace, guard)
        record = json.loads(data)
        entries = record["permissions"]
        if not any(p["path"] == destination.name for p in entries):
            return
        if failure == "unexpected":
            entries[0]["path"] = "unrelated.md"
            state.write_bytes(json.dumps(record).encode())
        else:
            patch.setattr(
                permissions, "read_contained_bytes", Mock(side_effect=OSError)
            )
        observed = state.read_bytes()
        raise OSError("Unconfirmed grant")

    console = Console(file=io.StringIO(), width=240)
    with monkeypatch.context() as patch:
        patch.setattr(permissions, "guarded_write_bytes", fail_verification)
        report = asyncio.run(
            publish_learning_outcome(
                tmp_path, stages, results, batch, baseline, console, None
            )
        )
    assert state.read_bytes() == observed
    assert read_outcome(results) == report
    assert report.permission_issue == "grant_unconfirmed"
    assert report.counts()["saved_count"] == 1
    saved, *remaining = report.proposals
    assert saved.markdown.encode() in destination.read_bytes()
    assert saved.actual_paths == (str(destination),)
    if filing:
        assert report.organization_status == "succeeded"
    else:
        assert len(remaining) == 2
        for pending in remaining:
            assert pending.reason == "publication_not_attempted"
            path = Path(pending.intended_path)
            assert pending.markdown.encode() not in path.read_bytes()
    for text in (console.file.getvalue(), Path(report.summary_path).read_text()):
        assert "could not verify which new permissions survived" in text


@pytest.mark.race
def test_confirmed_append_survives_an_unparseable_grant_observation(
    tmp_path, monkeypatch
):
    from crewplane.artifacts.memory import permissions
    from crewplane.core.memory.markdown import MAX_MARKDOWN_LINES

    root, topic = save_release_rule(tmp_path, "- Run smoke tests.")
    baseline = capture_snapshot(tmp_path)
    before = Permissions.read(baseline)
    results, stages, pending = retained_run(tmp_path, baseline, "append")
    persist = permissions.guarded_write_bytes

    def exceed_parse_budget(fd, name, data, replace, guard):
        topic.write_bytes(b"\n" * (MAX_MARKDOWN_LINES + 1))
        persist(fd, name, data, replace, guard)

    monkeypatch.setattr(permissions, "guarded_write_bytes", exceed_parse_budget)
    report = asyncio.run(
        publish_learning_outcome(
            tmp_path,
            stages,
            results,
            pending,
            baseline,
            Console(file=io.StringIO()),
            None,
        )
    )
    assert read_outcome(results) == report
    assert report.proposals[0].markdown.encode() in root.read_bytes()
    assert report.proposals[0].disposition == "saved"
    assert report.permission_issue == "grant_failed"
    assert Permissions.read(baseline) == before


def test_failed_first_grant_verifies_absence_in_new_state_directory(
    tmp_path, monkeypatch
):
    from unittest.mock import Mock

    from crewplane.artifacts.memory import permissions

    root = initialize_memory(tmp_path)
    baseline = capture_snapshot(tmp_path)
    results, _, pending = retained_run(tmp_path, baseline)
    monkeypatch.setattr(
        permissions, "guarded_write_bytes", Mock(side_effect=PermissionError)
    )
    report = asyncio.run(save_lessons(baseline, pending, results))
    assert report.proposals[0].disposition == "saved"
    assert report.proposals[0].markdown.encode() in root.read_bytes()
    assert not (tmp_path / ".crewplane/memory-state/permissions.json").exists()
    assert report.permission_issue == "grant_failed"


@pytest.mark.race
@pytest.mark.parametrize("rename", [False, True])
@pytest.mark.parametrize("update", [False, True])
def test_grant_failure_refreshes_confirmed_save_paths(
    tmp_path, monkeypatch, rename, update
):
    from crewplane.artifacts.memory import permissions

    _, saved = asyncio.run(save_initial(tmp_path))
    path = Path(saved.proposals[0].intended_path)
    moved = path.with_name("renamed.md")
    baseline = capture_snapshot(tmp_path)
    results, stages, batch = retained_run(tmp_path, baseline, "another")
    pending = replacement(baseline, batch) if update else batch
    publish = permissions.guarded_write_bytes

    def edit_before_grant(fd, name, data, replace, guard):
        if json.loads(data)["permissions"]:
            assert pending.proposals[0].markdown.encode() in path.read_bytes()
            if rename:
                path.rename(moved)
            else:
                path.unlink()
        publish(fd, name, data, replace, guard)

    monkeypatch.setattr(permissions, "guarded_write_bytes", edit_before_grant)
    final = asyncio.run(
        publish_learning_outcome(
            tmp_path,
            stages,
            results,
            pending,
            baseline,
            Console(file=io.StringIO()),
            None,
        )
    )
    assert read_outcome(results) == final
    assert final.permission_issue == "grant_failed"
    assert final.counts()["saved_count"] == 1
    (proposal,) = final.proposals
    assert proposal.actual_paths == ((str(moved),) if rename else ())
    assert proposal.last_confirmed_paths == (str(moved if rename else path),)
    if not rename:
        assert proposal.reason == "current_location_unconfirmed"


@pytest.mark.parametrize("alias", [True, False], ids=["same-file", "distinct-files"])
def test_unicode_topic_identity_controls_blocked_replacement_and_addition(
    tmp_path, monkeypatch, alias
):
    root = initialize_memory(tmp_path)
    root.write_bytes(b"- Use the original policy.\n")
    write_topic_variants(
        root.with_name("café.md"), root.with_name("cafe\u0301.md"), monkeypatch, alias
    )
    baseline = capture_snapshot(tmp_path)
    results, _, batch = retained_run(tmp_path, baseline)
    update = replacement(
        baseline,
        batch,
        target_body="original policy",
        markdown="- Read [policy](caf%C3%A9.md).",
    ).proposals[0]
    addition = batch.proposals[0].model_copy(
        update={
            "proposal_id": "a" * 64,
            "markdown": "- Read [policy](cafe%CC%81.md).",
        }
    )
    pending = batch.model_copy(update={"proposals": (addition, update)})

    report = asyncio.run(save_lessons(baseline, pending, results))

    proposed, blocked = report.proposals
    assert blocked.disposition == "unsaved"
    if alias:
        assert proposed.disposition == "duplicate"
        assert proposed.duplicate_of == blocked.proposal_id
        assert root.read_bytes() == baseline.root_file.data
    else:
        assert proposed.disposition == "saved"
        assert addition.markdown.encode() in root.read_bytes()


@pytest.mark.parametrize("addition_first", [False, True])
def test_disputed_opaque_link_blocks_matching_addition(tmp_path, addition_first):
    root = initialize_memory(tmp_path)
    before = root.read_bytes()
    topic = root.with_name("notes.md")
    topic.write_bytes(b"- Use the original policy.\n")
    baseline = capture_snapshot(tmp_path)
    results, _, batch = retained_run(tmp_path, baseline)
    advice = "- Read [Log](../outside/log%FF.txt#line)."
    blocked = replacement(
        baseline, batch, target_body="original policy", markdown=advice, path=topic.name
    ).proposals[0]
    assert blocked.reason == "replacement_permission_unavailable"
    addition = batch.proposals[0].model_copy(
        update={"proposal_id": "a" * 64, "markdown": advice}
    )
    proposals = (addition, blocked) if addition_first else (blocked, addition)
    pending = batch.model_copy(update={"proposals": proposals})

    report = asyncio.run(save_lessons(baseline, pending, results))

    assert report.counts()["saved_count"] == 0
    matching = report.proposals[0 if addition_first else 1]
    assert matching.duplicate_of == blocked.proposal_id
    assert root.read_bytes() == before
    assert topic.read_bytes() == b"- Use the original policy.\n"


@pytest.mark.race
@pytest.mark.parametrize("decision", ["conflict", "replace"])
def test_locked_matching_blocks_addition_repeating_disputed_alias(
    tmp_path, monkeypatch, decision
):
    root = initialize_memory(tmp_path)
    root.write_bytes(b"- Use the original policy.\n")
    topic = root.with_name("checks.md")
    write_topic_case_variants(topic, monkeypatch, True)
    baseline = capture_snapshot(tmp_path)
    results, _, batch = retained_run(tmp_path, baseline)
    advice = "- Read [policy](CHECKS.md#rollback)."
    independent = batch.proposals[0]
    addition = independent.model_copy(
        update={"proposal_id": "a" * 64, "markdown": advice.replace("CHECKS", "checks")}
    )
    if decision == "conflict":
        (section,) = baseline.sections_by_path[root.name]
        disputed = independent.model_copy(
            update={
                "markdown": advice,
                "comparison": LessonComparison(
                    decision="conflict",
                    section_ids=(section.identity,),
                    explanation="The policy references disagree.",
                    missing_decision="Select the approved policy.",
                ),
                "conflicting_sections": (SectionRevision.capture(section),),
            }
        ).unsaved("conflicting_current_memory")
    else:
        disputed = replacement(
            baseline, batch, target_body="original policy", markdown=advice
        ).proposals[0]
    disputed = disputed.model_copy(update={"proposal_id": "b" * 64})
    pending = batch.model_copy(update={"proposals": (addition, disputed, independent)})
    staged = tmp_path / "staged.md"
    staged.write_bytes(topic.read_bytes())
    staged.replace(topic)

    report = asyncio.run(save_lessons(baseline, pending, results))

    matching, blocked, saved = report.proposals
    assert matching.duplicate_of == blocked.proposal_id
    assert blocked.disposition == "unsaved"
    assert saved.disposition == "saved"
    data = root.read_bytes()
    assert b"original policy" in data
    assert b"[policy]" not in data
    assert independent.markdown.encode() in data


def refreshed_topic_batch(
    tmp_path, monkeypatch, original="Follow [policy](checks.md#rollback) for releases."
):
    root = initialize_memory(tmp_path)
    topic = root.with_name("checks.md")
    write_topic_case_variants(topic, monkeypatch, True)
    root.write_bytes(b"- Always verify releases manually.\n")
    revised = "- Verify [rollbacks](checks.md#rollback) before releases."
    save_topic(tmp_path, "permitted", None, original)
    baseline = capture_snapshot(tmp_path)
    results, stages, batch = retained_run(tmp_path, baseline)
    item = authority(
        tmp_path,
        replacement_decision(original, revised)
        + "\n"
        + replacement_decision(
            "Always verify releases manually.",
            revised.replace("checks.md", "CHECKS.md"),
        ),
    )
    update = replacement(
        baseline,
        batch,
        item=item,
        target_body=memory_bullet(original),
        markdown=revised,
    ).proposals[0]
    staged = tmp_path / "staged.md"
    staged.write_bytes(topic.read_bytes())
    staged.replace(topic)
    return root, baseline, results, stages, batch, update


def publish_alias_batch(baseline, results, stages, batch, proposals):
    pending = batch.model_copy(update={"proposals": proposals})
    console = Console(file=io.StringIO())
    outcome = asyncio.run(
        publish_learning_outcome(
            baseline.project_root, stages, results, pending, baseline, console, None
        )
    )
    assert read_outcome(results) == outcome
    return outcome.proposals


@pytest.mark.race
@pytest.mark.parametrize("order", ["addition-only", "addition-first", "update-first"])
def test_refreshed_alias_cannot_restore_superseded_advice(tmp_path, monkeypatch, order):
    root, baseline, results, stages, batch, update = refreshed_topic_batch(
        tmp_path, monkeypatch
    )
    repeat = batch.proposals[0].model_copy(
        update={
            "proposal_id": "a" * 64,
            "markdown": "- Follow [policy](CHECKS.md#rollback) for releases.",
        }
    )
    proposals = {
        "addition-only": (repeat,),
        "addition-first": (repeat, update),
        "update-first": (update, repeat),
    }[order]
    final = publish_alias_batch(baseline, results, stages, batch, proposals)
    addition = next(p for p in final if p.operation == "add")
    assert addition.disposition == "duplicate"
    data = root.read_bytes()
    if order == "addition-only":
        assert addition.reason == "already_present"
        assert addition.actual_paths == (str(root),)
        assert data == baseline.root_file.data
    else:
        assert next(p for p in final if p.operation == "update").disposition == "saved"
        assert update.markdown.encode() in data
        assert b"Follow [policy]" not in data
        assert not addition.actual_paths
    assert len(current_permissions(capture_snapshot(tmp_path))) == 1


@pytest.mark.race
@pytest.mark.parametrize("addition_first", [True, False])
def test_refreshed_alias_keeps_verification_in_replacement_receipt(
    tmp_path, monkeypatch, addition_first
):
    root, baseline, results, stages, batch, update = refreshed_topic_batch(
        tmp_path, monkeypatch
    )
    addition = batch.proposals[0].model_copy(
        update={
            "proposal_id": "a" * 64,
            "markdown": update.markdown.replace("checks.md", "CHECKS.md"),
            "qualifications": (PARTIAL_VERIFICATION,),
        }
    )
    proposals = (addition, update) if addition_first else (update, addition)
    final = publish_alias_batch(baseline, results, stages, batch, proposals)
    saved, duplicate = sorted(final, key=lambda p: p.operation == "add")
    assert saved.disposition == "saved"
    assert duplicate.duplicate_of == saved.proposal_id
    assert saved.evidence == update.evidence
    assert PARTIAL_VERIFICATION in saved.qualifications
    assert PARTIAL_VERIFICATION not in saved.markdown
    assert PARTIAL_VERIFICATION.encode() not in root.read_bytes()


@pytest.mark.race
@pytest.mark.parametrize("manual_first", [True, False])
def test_refreshed_alias_blocks_competing_replacements_before_permission_filter(
    tmp_path, monkeypatch, manual_first
):
    root, baseline, results, stages, batch, update = refreshed_topic_batch(
        tmp_path, monkeypatch
    )
    manual_batch = replacement(
        baseline,
        batch,
        item=evidence_receipt(update.comparison.authority_quote).model_copy(
            update={"source_locator": update.evidence[0].source_locator}
        ),
        target_body="manually",
        markdown=update.markdown.replace("checks.md", "CHECKS.md"),
    )
    manual = manual_batch.proposals[0].model_copy(update={"proposal_id": "b" * 64})
    assert manual.reason == "replacement_permission_unavailable"
    independent = batch.proposals[0].model_copy(update={"proposal_id": "c" * 64})
    targets = (manual, update) if manual_first else (update, manual)
    final = publish_alias_batch(
        baseline, results, stages, batch, (*targets, independent)
    )
    first, second, saved = final
    assert first.disposition == second.disposition == "unsaved"
    permitted = second if manual_first else first
    assert permitted.reason == "replacement_would_duplicate_rule"
    assert saved.disposition == "saved"
    data = root.read_bytes()
    assert data.startswith(baseline.root_file.data)
    assert independent.markdown.encode() in data


@pytest.mark.race
@pytest.mark.parametrize("addition_first", [True, False])
@pytest.mark.parametrize(
    "primary_operation, qualified, grouped",
    [
        ("update", False, True),
        ("update", True, True),
        ("add", False, True),
        ("add", True, True),
        ("add", True, False),
    ],
)
def test_refreshed_alias_noop_has_readable_prepared_receipt(
    tmp_path, monkeypatch, addition_first, primary_operation, qualified, grouped
):
    original = "Follow [policy](checks.md#rollback) for releases."
    equivalent = memory_bullet(
        original.replace("checks.md", "CHECKS.md") if grouped else original
    )
    if qualified:
        original += f"\n{PARTIAL_VERIFICATION}"
        if grouped and primary_operation == "add":
            equivalent = memory_bullet(original.replace("checks.md", "CHECKS.md"))
    root, baseline, results, stages, batch, update = refreshed_topic_batch(
        tmp_path, monkeypatch, original
    )
    markdown = memory_bullet(original.replace("checks.md", "CHECKS.md"))
    if primary_operation == "update":
        proposal = replacement(
            baseline, batch, target_body=memory_bullet(original), markdown=markdown
        ).proposals[0]
    else:
        proposal = batch.proposals[0].model_copy(update={"markdown": markdown})
    if qualified:
        proposal = proposal.model_copy(
            update={"qualifications": (PARTIAL_VERIFICATION,)}
        )
    addition = batch.proposals[0].model_copy(
        update={"proposal_id": "a" * 64, "markdown": equivalent}
    )
    proposals = (addition, proposal) if addition_first else (proposal, addition)
    classified = ProposalBatchClassifier(baseline.lesson_matcher).recheck_publication(
        proposals
    )
    if grouped:
        primary, duplicate = sorted(
            classified, key=lambda p: p.duplicate_of is not None
        )
        assert primary.disposition == "pending"
        assert duplicate.duplicate_of == primary.proposal_id
        if primary_operation == "update":
            assert primary.proposal_id == proposal.proposal_id
    else:
        assert all(p.disposition == "pending" for p in classified)
    pending = batch.model_copy(update={"proposals": classified})

    planned = prepare_publication(baseline, pending).outcome
    prepare_delivery(stages, results, planned, Console(file=io.StringIO()))
    receipt = read_outcome(results)

    assert receipt.report_status == "prepared"
    assert not receipt.writes
    assert receipt.proposals == planned.proposals
    for entry in receipt.proposals:
        assert entry.disposition == "duplicate"
        assert entry.duplicate_of is None
        if (
            qualified
            and not (grouped and primary_operation == "add")
            and entry.proposal_id == addition.proposal_id
        ):
            assert not entry.actual_paths
        else:
            assert entry.actual_paths == (str(root),)
    summary = Path(receipt.summary_path).read_text(encoding="utf-8")
    if qualified and not (grouped and primary_operation == "add"):
        assert "1 already present, 1 duplicate location unconfirmed" in summary
    else:
        assert "Both lessons already exist" in summary
    assert root.read_bytes() == baseline.root_file.data
    (permission,) = current_permissions(capture_snapshot(tmp_path)).values()
    assert permission.issuance_id == update.permission_id


@pytest.mark.race
def test_refreshed_alias_replacement_keeps_existing_revision(tmp_path, monkeypatch):
    root, baseline, results, stages, batch, update = refreshed_topic_batch(
        tmp_path, monkeypatch
    )
    original = "- Follow [policy](checks.md#rollback) for releases."
    equivalent = original.replace("checks.md", "CHECKS.md")
    proposal = replacement(
        baseline, batch, target_body=original, markdown=equivalent
    ).proposals[0]
    assert not baseline.lesson_matcher.find_matching_advice(root.name, equivalent)

    (final,) = publish_alias_batch(baseline, results, stages, batch, (proposal,))

    assert (final.disposition, final.reason) == ("duplicate", "already_present")
    assert final.actual_paths == (str(root),)
    assert root.read_bytes() == baseline.root_file.data
    (entry,) = current_permissions(capture_snapshot(tmp_path)).values()
    assert entry.issuance_id == update.permission_id


@pytest.mark.race
@pytest.mark.parametrize("overlap", [False, True], ids=["three-targets", "overlap"])
@pytest.mark.parametrize("alias_first", [False, True])
def test_refreshed_alias_counts_previously_rejected_targets(
    tmp_path, monkeypatch, overlap, alias_first
):
    root = initialize_memory(tmp_path)
    topic = root.with_name("checks.md")
    write_topic_case_variants(topic, monkeypatch, True)
    targets = ["Check staging.", "Check production.", "Check releases."]
    if overlap:
        targets[1] = targets[0]
    for index, body in enumerate(dict.fromkeys(targets)):
        save_topic(tmp_path, f"target-{index}", None, body)
    baseline = capture_snapshot(tmp_path)
    results, stages, batch = retained_run(tmp_path, baseline)
    rule = "- Follow [policy](checks.md#rollback)."
    advice = [
        rule,
        "- Run extra checks." if overlap else rule,
        rule.replace("checks", "CHECKS"),
    ]
    item = authority(
        tmp_path,
        "\n".join(
            replacement_decision(body, revised)
            for body, revised in zip(targets, advice, strict=True)
        ),
    )
    proposals = tuple(
        replacement(baseline, batch, item, body, revised)
        .proposals[0]
        .model_copy(update={"proposal_id": key * 64})
        for key, body, revised in zip("abc", targets, advice, strict=True)
    )
    staged = tmp_path / "staged.md"
    staged.write_bytes(topic.read_bytes())
    staged.replace(topic)
    permissions = current_permissions(baseline)
    classified = ProposalBatchClassifier(baseline.lesson_matcher).classify(
        proposals, frozenset(permissions)
    )
    rejection = (
        "overlapping_replacement_targets"
        if overlap
        else "replacement_would_duplicate_rule"
    )
    assert [p.reason for p in classified] == [rejection, rejection, ""]
    assert classified[2].disposition == "pending"
    ordered = classified[::-1] if alias_first else classified

    final = publish_alias_batch(baseline, results, stages, batch, ordered)

    assert all(p.disposition == "unsaved" for p in final)
    assert [p.reason for p in sorted(final, key=lambda p: p.proposal_id)] == [
        rejection,
        rejection,
        "replacement_would_duplicate_rule",
    ]
    assert root.read_bytes() == baseline.root_file.data
    assert current_permissions(capture_snapshot(tmp_path)) == permissions


@pytest.mark.race
def test_duplicate_only_refreshes_replaced_topic_alias(tmp_path, monkeypatch):
    root = initialize_memory(tmp_path)
    topic = root.with_name("checks.md")
    write_topic_case_variants(topic, monkeypatch, True)
    root.write_bytes(b"- Read [policy](checks.md#rollback).\n")
    baseline = capture_snapshot(tmp_path)
    results, stages, batch = retained_run(tmp_path, baseline)
    addition = batch.proposals[0].model_copy(
        update={"markdown": "- Read [policy](CHECKS.md#rollback)."}
    )
    classified = ProposalBatchClassifier(baseline.lesson_matcher).classify(
        (addition,), frozenset()
    )
    assert classified[0].reason == "already_present"
    assert classified[0].actual_paths == (str(root),)
    staged = tmp_path / "staged.md"
    staged.write_bytes(topic.read_bytes())
    staged.replace(topic)
    pending = batch.model_copy(update={"proposals": classified})

    prepared = prepare_publication(baseline, pending).outcome
    assert prepared.proposals == classified
    (final,) = publish_alias_batch(baseline, results, stages, batch, classified)
    assert final == classified[0]
    assert root.read_bytes() == baseline.root_file.data


@pytest.mark.race
@pytest.mark.parametrize("qualified_first", [True, False])
@pytest.mark.parametrize("matching", [True, False])
@pytest.mark.parametrize("interrupted", [False, True])
def test_refreshed_alias_saved_primary_checks_complete_advice(
    tmp_path, monkeypatch, qualified_first, matching, interrupted
):
    root, baseline, results, stages, batch, _ = refreshed_topic_batch(
        tmp_path, monkeypatch
    )
    advice = "Read [policy](checks.md#rollback) before running tests."
    qualified = batch.proposals[0].model_copy(
        update={
            "markdown": memory_bullet(advice),
            "qualifications": (PARTIAL_VERIFICATION,),
        }
    )
    other = batch.proposals[0].model_copy(
        update={
            "proposal_id": "a" * 64,
            "markdown": memory_bullet(advice.replace("checks.md", "CHECKS.md"))
            + ("" if matching else f"\n  {PARTIAL_VERIFICATION}"),
        }
    )
    if not matching:
        other = other.unsaved("execution_warning_in_guidance")
    proposals = (qualified, other) if qualified_first else (other, qualified)
    classified = ProposalBatchClassifier(baseline.lesson_matcher).recheck_publication(
        proposals
    )
    assert classified == proposals
    if interrupted:

        def fail_readback(project, path, limit):
            del limit
            assert project == tmp_path and path == f".crewplane/memory/{root.name}"
            raise OSError("Readback interrupted after the append.")

        monkeypatch.setattr(publication_io, "read_contained_bytes", fail_readback)
    final = publish_alias_batch(baseline, results, stages, batch, classified)
    if interrupted:
        assert read_outcome(results).permission_issue == "interrupted"

    saved, duplicate = sorted(final, key=lambda p: p.disposition == "duplicate")
    assert saved.disposition == "saved"
    assert saved.proposal_id == (proposals[0] if matching else qualified).proposal_id
    assert PARTIAL_VERIFICATION in saved.qualifications
    assert saved.actual_paths == (str(root),)
    assert PARTIAL_VERIFICATION.encode() not in root.read_bytes()
    assert duplicate.duplicate_of == saved.proposal_id
    assert duplicate.actual_paths == (saved.actual_paths if matching else ())
    summary = Path(batch.summary_path).read_text(encoding="utf-8")
    assert ("1 already present" in summary) is matching
    assert ("1 repeated proposal" in summary) is not matching


@pytest.mark.race
@pytest.mark.parametrize("changed", [False, True], ids=["same-bytes", "edited"])
def test_preliminary_preparation_verifies_replaced_topic_alias(
    tmp_path, monkeypatch, changed
):
    root = initialize_memory(tmp_path)
    before = root.read_bytes()
    topic = root.with_name("checks.md")
    write_topic_case_variants(topic, monkeypatch, True)
    baseline = capture_snapshot(tmp_path)
    results, stages, batch = retained_run(tmp_path, baseline)
    advice = "- Read [policy](CHECKS.md#rollback)."
    addition = batch.proposals[0].model_copy(update={"markdown": advice})
    pending = batch.model_copy(update={"proposals": (addition,)})
    staged = tmp_path / "staged.md"
    content = topic.read_bytes() + (b"\n- External edit.\n" if changed else b"")
    staged.write_bytes(content)
    staged.replace(topic)

    report = asyncio.run(
        publish_learning_outcome(
            tmp_path,
            stages,
            results,
            pending,
            baseline,
            Console(file=io.StringIO()),
            None,
        )
    )

    assert read_outcome(results) == report
    assert report.baseline_id == baseline.snapshot_id
    assert topic.read_bytes() == content
    (proposal,) = report.proposals
    if changed:
        assert (proposal.disposition, proposal.reason) == ("unsaved", "source_changed")
        assert root.read_bytes() == before
        assert not current_permissions(capture_snapshot(tmp_path))
    else:
        assert proposal.disposition == "saved"
        assert advice.encode() in root.read_bytes()
        assert len(current_permissions(capture_snapshot(tmp_path))) == 1


@pytest.mark.race
@pytest.mark.parametrize("action", ["replace", "file"])
def test_locked_matching_refreshes_identical_topic_replacement(
    tmp_path, monkeypatch, action
):
    from crewplane.artifacts.memory import organizer, writer

    root = initialize_memory(tmp_path)
    topic = root.with_name("checks.md")
    write_topic_case_variants(topic, monkeypatch, True)
    destination = root.with_name("release.md")
    destination.write_bytes(b"# Release\n")
    rule = "- Read [policy](checks.md#rollback)."
    results, saved = asyncio.run(save_initial(tmp_path, rule, topic="Release"))
    human = root.with_name("manual.md")
    copy = b"- Read [policy](CHECKS.md#rollback).\n"
    human.write_bytes(copy)
    before = root.read_bytes()
    staged = tmp_path / "staged.md"
    staged.write_bytes(topic.read_bytes())
    lock = writer.writer_lock

    def replace_before_lock(snapshot):
        staged.replace(topic)
        return lock(snapshot)

    if action == "replace":
        baseline = capture_snapshot(tmp_path)
        results, _, outcome = retained_run(tmp_path, baseline, "replace")
        pending = replacement(baseline, outcome, target_body=rule)
        monkeypatch.setattr(writer, "writer_lock", replace_before_lock)
        report = asyncio.run(save_lessons(baseline, pending, results))
        assert report.proposals[0].reason == "multiple_live_copies"
    else:
        monkeypatch.setattr(organizer, "writer_lock", replace_before_lock)
        report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
        assert report.proposals[0].actual_paths == (str(root),)

    assert not staged.exists()
    assert root.read_bytes() == before
    assert destination.read_bytes() == b"# Release\n"
    assert human.read_bytes() == copy
    assert len(current_permissions(capture_snapshot(tmp_path))) == 1


def prepare_three_replacements(tmp_path, monkeypatch):
    from crewplane.artifacts.memory import organizer

    root = initialize_memory(tmp_path)
    write_topic_case_variants(root.with_name("a.md"), monkeypatch, True)
    changes = {
        "a": ("- Inspect logs.", "- Inspect archived logs."),
        "b": ("- Check storage.", "- Check disk space."),
        "c": ("- Verify backup.", "- Follow [recovery](A.md#rollback)."),
    }
    for topic, rules in changes.items():
        if topic != "a":
            root.with_name(f"{topic}.md").write_bytes(f"# {topic}\n".encode())
        results, saved = asyncio.run(
            save_initial(tmp_path, rules[0], topic=topic, key=topic)
        )
        filed = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
        assert filed.proposals[0].actual_paths == (str(root.with_name(f"{topic}.md")),)

    baseline = capture_snapshot(tmp_path)
    results, stages, batch = retained_run(tmp_path, baseline, "update")
    proposals = []
    for topic, (old, new) in changes.items():
        decision = replacement_decision(old, new)
        source = results / f"{topic}.txt"
        source.write_bytes(decision.encode())
        item = evidence_receipt(decision).model_copy(
            update={"source_locator": str(source)}
        )
        update = replacement(baseline, batch, item, old, new, f"{topic}.md")
        proposals.append(
            update.proposals[0].model_copy(update={"proposal_id": topic * 64})
        )
    pending = batch.model_copy(update={"proposals": tuple(proposals)})
    prepared = prepare_publication(baseline, pending).outcome
    assert [write.path for write in prepared.writes] == ["a.md", "b.md", "c.md"]
    return root, baseline, results, stages, prepared, changes


def assert_restored_topic_blocked(tmp_path, topic, original, rule):
    topic.write_bytes(original)
    restored = capture_snapshot(tmp_path)
    results, _, batch = retained_run(tmp_path, restored, "restored")
    pending = replacement(restored, batch, target_body=rule, path=topic.name)
    blocked = asyncio.run(save_lessons(restored, pending, results))
    assert blocked.proposals[0].reason == "replacement_permission_unavailable"
    assert topic.read_bytes() == original


@pytest.mark.race
@pytest.mark.parametrize("batch_kind", ["empty", "pending", "duplicate", "update"])
@pytest.mark.parametrize("restore_before_lock", [False, True])
def test_edit_during_extraction_retires_only_the_lost_permission(
    tmp_path, monkeypatch, batch_kind, restore_before_lock
):
    from crewplane.cli.memory import learning

    rule = "- Limit payment retries to two attempts."
    root, topic = save_release_rule(tmp_path, rule)
    original = topic.read_bytes()
    peer = "- Keep audit records."
    asyncio.run(save_initial(tmp_path, peer, key="peer"))
    baseline = capture_snapshot(tmp_path)
    (peer_grant,) = (
        p for p in Permissions.read(baseline).entries if p.path == root.name
    )
    results, stages, batch = retained_run(tmp_path, baseline, "observe")
    if batch_kind == "empty":
        batch = batch.model_copy(update={"proposals": ()})
    elif batch_kind == "duplicate":
        addition = batch.proposals[0].model_copy(update={"markdown": peer})
        proposals = ProposalBatchClassifier(baseline.lesson_matcher).classify(
            (addition,), frozenset()
        )
        assert proposals[0].disposition == "duplicate"
        batch = batch.model_copy(update={"proposals": proposals})
    elif batch_kind == "update":
        batch = replacement(baseline, batch, target_body=rule, path=topic.name)

    manual = original.replace(b"two attempts", b"four attempts")
    topic.write_bytes(manual)
    if restore_before_lock:

        def restore_after_preparation(*args):
            delivered = prepare_delivery(*args)
            prepared = read_outcome(results)
            assert prepared.receipt_delivery == "prepared"
            if batch_kind in {"pending", "update"}:
                assert prepared.proposals[0].reason == "source_changed"
            topic.write_bytes(original)
            return delivered

        monkeypatch.setattr(learning, "prepare_delivery", restore_after_preparation)

    outcome = asyncio.run(
        publish_learning_outcome(
            tmp_path,
            stages,
            results,
            batch,
            baseline,
            Console(file=io.StringIO()),
            None,
        )
    )

    assert read_outcome(results) == outcome
    assert not outcome.permission_retirement_failed
    if batch_kind in {"pending", "update"}:
        assert outcome.proposals[0].reason == "source_changed"
    else:
        assert outcome.proposals == batch.proposals
    assert not (results / JOURNAL).exists()
    assert root.read_bytes() == baseline.root_file.data
    assert topic.read_bytes() == (original if restore_before_lock else manual)
    retained = Permissions.read(capture_snapshot(tmp_path)).entries
    assert retained == (peer_grant,)
    assert_restored_topic_blocked(tmp_path, topic, original, rule)


@pytest.mark.race
def test_preparation_retires_losses_from_both_observations_and_preserves_reissue(
    tmp_path, monkeypatch
):
    from crewplane.cli.memory import learning

    root, topic = save_release_rule(tmp_path, "- Keep a backup.")
    saved_topic = topic.read_bytes()
    old = "Require one reviewer."
    initial = root.read_bytes()
    save_topic(tmp_path, "original", None, old)
    original = root.read_bytes()
    (old_grant,) = (
        p
        for p in Permissions.read(capture_snapshot(tmp_path)).entries
        if p.path == root.name
    )
    topic.unlink()
    observation = PermissionObservation.capture(tmp_path)
    results, stages, batch = retained_run(tmp_path, observation.snapshot, "observe")
    topic.write_bytes(saved_topic)
    root.write_bytes(initial)

    def reissue_after_preparation(*args):
        prepared = prepare_delivery(*args)
        assert prepared.proposals[0].reason == "source_changed"
        save_topic(tmp_path, "new", None, old)
        return prepared

    monkeypatch.setattr(learning, "prepare_delivery", reissue_after_preparation)
    result = asyncio.run(
        publish_learning_outcome(
            tmp_path,
            stages,
            results,
            batch,
            observation.snapshot,
            Console(file=io.StringIO()),
            None,
            observation.lost_issuance_ids,
        )
    )

    assert result.proposals[0].disposition == "unsaved"
    assert not result.permission_retirement_failed
    assert root.read_bytes() == original
    (fresh,) = Permissions.read(capture_snapshot(tmp_path)).entries
    assert fresh.revision == old_grant.revision
    assert fresh.issuance_id != old_grant.issuance_id


@pytest.mark.race
@pytest.mark.parametrize("phase", ["append", "filing", "grant", "retirement"])
def test_restoration_before_unlock_cannot_erase_an_observed_loss(
    tmp_path, monkeypatch, phase
):
    from crewplane.artifacts.memory import organizer, permissions
    from crewplane.artifacts.memory.snapshot import SourceChanged

    rule = "- Run smoke tests."
    root, topic = save_release_rule(tmp_path, rule)
    original = topic.read_bytes()
    if phase == "filing":
        root.with_name("checks.md").write_bytes(b"# Checks\n")
        results, saved = save_topic(tmp_path, "checks", "Checks", "Inspect the logs.")
        operation = organizer.organize_lessons(tmp_path, results, saved)
    else:
        if phase == "retirement":
            topic.unlink()
        baseline = capture_snapshot(tmp_path)
        results, _, batch = retained_run(tmp_path, baseline, "append")
        operation = save_lessons(baseline, batch, results)

    owner = permissions if phase in {"grant", "retirement"} else publication_io
    write = owner.guarded_write_bytes

    def change_during_guard(fd, name, data, replace, guard):
        monkeypatch.setattr(owner, "guarded_write_bytes", write)
        if phase == "retirement":
            topic.write_bytes(original)
        else:
            topic.unlink()
        try:
            write(fd, name, data, replace, guard)
        except SourceChanged:
            topic.write_bytes(original)
            raise

    monkeypatch.setattr(owner, "guarded_write_bytes", change_during_guard)
    report = asyncio.run(operation)
    assert topic.read_bytes() == original
    assert not report.permission_retirement_failed
    if phase == "filing":
        assert report.organization_status == "unconfirmed"
    elif phase == "grant":
        assert report.permission_issue == "grant_failed"
    else:
        assert report.proposals[0].reason == "source_changed"
    assert_restored_topic_blocked(tmp_path, topic, original, rule)


@pytest.mark.race
@pytest.mark.parametrize("stage", ["prune", "append"])
@pytest.mark.parametrize("deny_retirement", [False, True])
def test_rejected_append_retires_missing_topic(
    tmp_path, monkeypatch, stage, deny_retirement
):
    from unittest.mock import Mock

    from crewplane.artifacts.memory import permissions

    rule = "- Run smoke tests."
    root, topic = save_release_rule(tmp_path, rule)
    original = topic.read_bytes()
    before = root.read_bytes()
    if stage == "prune":
        save_topic(tmp_path, "expired", None, "Keep the old backup.")
        root.write_bytes(before)
    baseline = capture_snapshot(tmp_path)
    results, _, batch = retained_run(tmp_path, baseline, "append")
    owner = permissions if stage == "prune" else publication_io
    write = owner.guarded_write_bytes

    def remove_before_guard(fd, name, data, replace, guard):
        monkeypatch.setattr(owner, "guarded_write_bytes", write)
        topic.unlink()
        if deny_retirement:
            monkeypatch.setattr(
                permissions, "guarded_write_bytes", Mock(side_effect=PermissionError)
            )
        write(fd, name, data, replace, guard)

    monkeypatch.setattr(owner, "guarded_write_bytes", remove_before_guard)
    final = asyncio.run(save_lessons(baseline, batch, results))
    assert final.proposals[0].reason == "source_changed"
    assert final.counts()["saved_count"] == 0
    assert root.read_bytes() == before
    assert not topic.exists()
    assert final.permission_issue is None
    assert final.permission_retirement_failed is deny_retirement
    if deny_retirement:
        assert Permissions.read(baseline).entries
        return
    assert_restored_topic_blocked(tmp_path, topic, original, rule)
    assert not Permissions.read(capture_snapshot(tmp_path)).entries


@pytest.mark.parametrize("duplicate", [False, True], ids=["empty", "duplicate"])
@pytest.mark.parametrize("failure", ["persist", "lock_denied", "timeout", "prepare"])
def test_failed_initial_retirement_without_a_write(
    tmp_path, monkeypatch, duplicate, failure
):
    from unittest.mock import Mock

    from crewplane.artifacts.memory import permissions, writer
    from crewplane.cli.memory import learning_report

    root, topic = save_release_rule(tmp_path, "- Run smoke tests.")
    topic.unlink()
    root.write_bytes(b"- Keep logs.\n")
    baseline = capture_snapshot(tmp_path)
    results, stages, batch = retained_run(tmp_path, baseline, "observe")
    proposals = ()
    if duplicate:
        addition = batch.proposals[0].model_copy(update={"markdown": "- Keep logs."})
        proposals = ProposalBatchClassifier(baseline.lesson_matcher).classify(
            (addition,), frozenset()
        )
        assert proposals[0].reason == "already_present"
    pending = batch.model_copy(update={"proposals": proposals})
    console = Console(file=io.StringIO(), width=240)
    if failure == "persist":
        monkeypatch.setattr(
            permissions, "guarded_write_bytes", Mock(side_effect=PermissionError)
        )
    elif failure == "prepare":
        persist = learning_report.persist_receipt

        def fail_preparation(path, outcome):
            return outcome.receipt_delivery != "prepared" and persist(path, outcome)

        monkeypatch.setattr(learning_report, "persist_receipt", fail_preparation)
    else:
        error = PermissionError if failure == "lock_denied" else TimeoutError
        monkeypatch.setattr(writer, "writer_lock", Mock(side_effect=error))
    final = asyncio.run(
        publish_learning_outcome(
            tmp_path, stages, results, pending, baseline, console, None
        )
    )
    assert read_outcome(results) == final
    assert final.permission_retirement_failed
    assert final.permission_issue is None
    assert final.proposals == proposals
    assert not final.writes
    assert not (results / JOURNAL).exists()
    assert root.read_bytes() == baseline.root_file.data
    assert Permissions.read(baseline).entries
    for report in (console.file.getvalue(), Path(final.summary_path).read_text()):
        assert "could not retire old permissions" in report
        assert "Markdown write was stopped" not in report
        if not duplicate:
            assert "No new lessons" in report


@pytest.mark.parametrize("phase", ["publication", "filing"])
@pytest.mark.parametrize("lost", [True, False])
def test_failed_writer_lock_warns_only_for_observed_losses(
    tmp_path, monkeypatch, phase, lost
):
    from unittest.mock import Mock

    from crewplane.artifacts.memory import organizer, writer

    root, topic = save_release_rule(tmp_path, "- Keep a backup.")
    results, saved = asyncio.run(save_initial(tmp_path, "- Keep logs.", key="log"))
    if lost:
        topic.unlink()
    before = root.read_bytes()
    state = tmp_path / ".crewplane/memory-state/permissions.json"
    grants = state.read_bytes()
    if phase == "filing":
        monkeypatch.setattr(organizer, "writer_lock", Mock(side_effect=PermissionError))
        result = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
        assert result.counts()["saved_count"] == 1
        assert result.proposals[0].actual_paths == (str(root),)
    else:
        monkeypatch.setattr(writer, "writer_lock", Mock(side_effect=PermissionError))
        baseline = capture_snapshot(tmp_path)
        results, stages, batch = retained_run(tmp_path, baseline, "observe")
        result = asyncio.run(
            publish_learning_outcome(
                tmp_path,
                stages,
                results,
                batch,
                baseline,
                Console(file=io.StringIO()),
                None,
            )
        )
        assert result.proposals[0].reason == "permission_denied"
        assert read_outcome(results) == result

    assert result.permission_retirement_failed is lost
    assert root.read_bytes() == before
    assert state.read_bytes() == grants


@pytest.mark.race
@pytest.mark.parametrize("prior_update", [False, True])
@pytest.mark.parametrize("deny_retirement", [False, True])
def test_interrupted_append_retires_missing_topic(
    tmp_path, monkeypatch, prior_update, deny_retirement
):
    from unittest.mock import Mock

    from crewplane.artifacts.memory import permissions

    rule = "- Run smoke tests."
    root, topic = save_release_rule(tmp_path, rule)
    baseline = capture_snapshot(tmp_path)
    results, stages, batch = retained_run(tmp_path, baseline, "append")
    if prior_update:
        rule = "- Inspect logs.\n\n  ### Rollback\n\n  Restore the backup."
        update = replacement(
            baseline,
            batch,
            target_body="Run smoke tests.",
            markdown=rule,
            path=topic.name,
        ).proposals[0]
        # This link requires the updated heading to reach disk before the append.
        addition = batch.proposals[0].model_copy(
            update={
                "proposal_id": "c" * 64,
                "markdown": "- See [undo](release.md#rollback).",
            }
        )
        batch = batch.model_copy(update={"proposals": (update, addition)})
    read = publication_io.read_contained_bytes
    original = b""

    def fail_readback(project, path, limit):
        nonlocal original
        if path != f".crewplane/memory/{root.name}":
            return read(project, path, limit)
        original = topic.read_bytes()
        assert rule.encode() in original
        topic.unlink()
        if deny_retirement:
            monkeypatch.setattr(
                permissions, "guarded_write_bytes", Mock(side_effect=PermissionError)
            )
        raise OSError("Append readback interrupted.")

    console = Console(file=io.StringIO(), width=240)
    with monkeypatch.context() as patch:
        patch.setattr(publication_io, "read_contained_bytes", fail_readback)
        final = asyncio.run(
            publish_learning_outcome(
                tmp_path, stages, results, batch, baseline, console, None
            )
        )

    assert read_outcome(results) == final
    assert final.counts()["saved_count"] == len(batch.proposals)
    assert final.proposals[-1].actual_paths == (str(root),)
    assert final.permission_issue == "interrupted"
    assert not current_permissions(capture_snapshot(tmp_path))
    assert final.permission_retirement_failed is deny_retirement
    if deny_retirement:
        assert Permissions.read(capture_snapshot(tmp_path)).entries
        summary = Path(final.summary_path).read_text(encoding="utf-8")
        for report in (summary, console.file.getvalue()):
            assert "could not retire old permissions during recovery" in report
            assert "issued no new permissions for the interrupted operation" in report
            assert "Markdown write was stopped" not in report
        return

    assert_restored_topic_blocked(tmp_path, topic, original, rule)
    assert not Permissions.read(capture_snapshot(tmp_path)).entries


@pytest.mark.race
@pytest.mark.parametrize("rename", [False, True])
def test_interrupted_publication_refreshes_previous_save(tmp_path, monkeypatch, rename):
    from crewplane.artifacts.memory import writer

    root, baseline, results, stages, prepared, changes = prepare_three_replacements(
        tmp_path, monkeypatch
    )
    first_path = root.with_name("a.md")
    moved = root.with_name("renamed.md")
    publish = writer.publish_operation
    confirmed = b""

    def edit_first_save(fd, snapshot, operation, *args):
        nonlocal confirmed
        if operation.path == "b.md":
            confirmed = first_path.read_bytes()
            assert changes["a"][1].encode() in confirmed
            if rename:
                first_path.rename(moved)
            else:
                first_path.unlink()
        publish(fd, snapshot, operation, *args)

    monkeypatch.setattr(writer, "publish_operation", edit_first_save)
    console = Console(file=io.StringIO(), width=240)
    final = asyncio.run(
        publish_learning_outcome(
            tmp_path, stages, results, prepared, baseline, console, None
        )
    )

    assert read_outcome(results) == final
    first, second, third = final.proposals
    assert final.permission_issue == "interrupted"
    assert first.disposition == "saved"
    assert first.actual_paths == ((str(moved),) if rename else ())
    assert first.last_confirmed_paths == (str(moved if rename else first_path),)
    assert first.current_location_unconfirmed is not rename
    assert second.reason == third.reason == "source_changed"
    for topic in ("b", "c"):
        assert changes[topic][0].encode() in root.with_name(f"{topic}.md").read_bytes()
    summary = Path(final.summary_path).read_text(encoding="utf-8")
    for report in (summary, console.file.getvalue()):
        assert str(moved if rename else first_path) in report
        if not rename:
            assert "last recorded location" in report.lower()

    if rename:
        moved.rename(first_path)
    else:
        first_path.write_bytes(confirmed)
    restored = capture_snapshot(tmp_path)
    results, _, batch = retained_run(tmp_path, restored, "restored")
    pending = replacement(restored, batch, target_body=changes["a"][1], path="a.md")
    blocked = asyncio.run(save_lessons(restored, pending, results))
    assert blocked.proposals[0].reason == "replacement_permission_unavailable"
    assert first_path.read_bytes() == confirmed
    assert {p.path for p in current_permissions(restored).values()} == {"c.md"}


@pytest.mark.race
@pytest.mark.parametrize("barrier", ["disabled", "checkout", "incomplete", "denied"])
def test_interrupted_publication_guards_permission_pruning(
    tmp_path, monkeypatch, barrier
):
    from crewplane.artifacts.memory import permissions, snapshot, writer

    root, baseline, results, _, prepared, _ = prepare_three_replacements(
        tmp_path, monkeypatch
    )
    first = root.with_name("a.md")
    state = tmp_path / ".crewplane/memory-state/permissions.json"
    before = b""
    publish = writer.publish_operation

    def deny_pruning(*args):
        del args
        raise PermissionError

    def lose_save(fd, current, operation, *args):
        nonlocal before
        if operation.path == "b.md":
            before = state.read_bytes()
            first.unlink()
            if barrier == "checkout":
                monkeypatch.setattr(
                    snapshot,
                    "checkout_identity",
                    lambda project: (str(project / "other"),),
                )
            elif barrier == "incomplete":
                root.with_name("broken.md").write_bytes(b"\xff")
            elif barrier == "denied":
                monkeypatch.setattr(permissions, "guarded_write_bytes", deny_pruning)
        publish(fd, current, operation, *args)

    monkeypatch.setattr(writer, "publish_operation", lose_save)
    enabled = first.exists if barrier == "disabled" else None
    final = asyncio.run(save_lessons(baseline, prepared, results, enabled))

    assert state.read_bytes() == before
    assert final.proposals[0].disposition == "saved"
    assert not final.proposals[0].actual_paths
    assert final.interrupted_replacements == (final.proposals[1].proposal_id,)
    assert final.permission_issue == "interrupted"
    assert final.permission_retirement_failed is (barrier == "denied")


@pytest.mark.race
@pytest.mark.parametrize(
    "failure", ["none", "source_changed", "grant_failed", "revocation_failed"]
)
def test_replan_resolves_alias_of_confirmed_topic(tmp_path, monkeypatch, failure):
    from crewplane.artifacts.memory import permissions, writer

    root, baseline, results, stages, prepared, changes = prepare_three_replacements(
        tmp_path, monkeypatch
    )
    source_changed = failure == "source_changed"
    publish = writer.publish_operation

    def lose_second_decision(fd, snapshot, operation, *args):
        if operation.path == "b.md":
            (results / "b.txt").unlink()
        try:
            publish(fd, snapshot, operation, *args)
        except writer.DecisionChanged:
            if source_changed:
                root.write_bytes(b"- External edit.\n")
            raise

    monkeypatch.setattr(writer, "publish_operation", lose_second_decision)
    persist = permissions.guarded_write_bytes

    def fail_third_permission(fd, name, data, replace, guard):
        if not (results / "b.txt").exists():
            published = changes["c"][1].encode() in root.with_name("c.md").read_bytes()
            if failure == ("grant_failed" if published else "revocation_failed"):
                raise PermissionError
        persist(fd, name, data, replace, guard)

    monkeypatch.setattr(permissions, "guarded_write_bytes", fail_third_permission)
    console = Console(file=io.StringIO(), width=240)
    final = asyncio.run(
        publish_learning_outcome(
            tmp_path, stages, results, prepared, baseline, console, None
        )
    )
    assert read_outcome(results) == final

    first, second, third = final.proposals
    assert first.disposition == "saved"
    assert second.reason == "replacement_proof_or_scope_changed"
    warnings = {
        "grant_failed": "could not save new permissions",
        "revocation_failed": "could not confirm removal of old permissions",
    }
    assert final.permission_issue == (failure if failure in warnings else "interrupted")
    summary = Path(final.summary_path).read_text(encoding="utf-8")
    for report in (summary, console.file.getvalue()):
        assert "Automatic editing is unavailable" in report
        if failure in warnings:
            assert warnings[failure] in report
    assert final.interrupted_replacements == (second.proposal_id,)
    if failure == "grant_failed":
        for invalid in [(second.proposal_id,) * 2, ("f" * 64,)]:
            with pytest.raises(ValueError, match="distinct updates"):
                type(final).model_validate(
                    {**final.model_dump(), "interrupted_replacements": invalid}
                )
    if failure == "revocation_failed":
        assert third.reason == "permissions_unavailable"
    elif source_changed:
        assert third.reason == "source_changed"
        assert root.read_bytes() == b"- External edit.\n"
    else:
        assert third.disposition == "saved"
        assert [op.path for op in read_journal(results).operations] == ["a.md", "c.md"]
    for topic, (old, new) in changes.items():
        expected = (
            old
            if topic == "b"
            or (topic == "c" and (source_changed or failure == "revocation_failed"))
            else new
        )
        assert expected.encode() in root.with_name(f"{topic}.md").read_bytes()


@pytest.mark.race
def test_decision_disappearing_after_revocation_stops_the_guarded_replacement(
    tmp_path, monkeypatch
):

    _, saved = asyncio.run(save_initial(tmp_path))
    baseline = capture_snapshot(tmp_path)
    results, _, outcome = retained_run(tmp_path, baseline, "update")
    proposal = replacement(baseline, outcome)
    source = Path(proposal.proposals[0].evidence[0].source_locator)
    publish = publication_io.guarded_write_bytes

    def lose_evidence(*args):
        assert not Permissions.read(baseline).entries
        source.unlink()
        publish(*args)

    monkeypatch.setattr(publication_io, "guarded_write_bytes", lose_evidence)
    final = asyncio.run(save_lessons(baseline, proposal, results))
    assert final.proposals[0].reason == "replacement_proof_or_scope_changed"
    assert final.permission_issue == "interrupted"
    assert "Automatic editing" in render_learning(final)
    assert (
        Path(saved.proposals[0].intended_path).read_bytes() == baseline.root_file.data
    )
    assert not Permissions.read(baseline).entries


def test_new_grants_that_exceed_capacity_preserve_pruned_set(tmp_path, monkeypatch):
    from crewplane.artifacts.memory import permissions

    _, saved = asyncio.run(save_initial(tmp_path))
    path = Path(saved.proposals[0].intended_path)
    asyncio.run(save_initial(tmp_path, "- Keep logs.", key="logs"))
    state = tmp_path / ".crewplane/memory-state/permissions.json"
    original = state.read_bytes()
    monkeypatch.setattr(permissions, "LIMIT", len(original))
    path.write_bytes(
        path.read_bytes().replace(
            saved.proposals[0].markdown.encode(), b"- Human rule."
        )
    )
    baseline = capture_snapshot(tmp_path)
    (remaining,) = current_permissions(baseline).values()
    results, _, batch = retained_run(
        tmp_path, baseline, "large", "Detailed checks " * 15
    )
    final = asyncio.run(save_lessons(baseline, batch, results))
    assert final.proposals[0].disposition == "saved"
    assert final.permission_issue == "capacity_limit"
    assert "1 MiB" in render_learning(final)
    assert Permissions.read(capture_snapshot(tmp_path)).entries == (remaining,)
    assert batch.proposals[0].markdown.encode() in path.read_bytes()


def test_invalid_permission_topic_does_not_block_an_independent_addition(tmp_path):
    root = initialize_memory(tmp_path)
    baseline = capture_snapshot(tmp_path)
    results, _, outcome = retained_run(tmp_path, baseline, topic="Logs")
    (valid,) = outcome.proposals
    malformed = valid.model_copy(
        update={
            "proposal_id": "e" * 64,
            "markdown": "- Inspect backups.",
            "topic": "Bad\nlabel",
        }
    )
    batch = outcome.model_copy(update={"proposals": (malformed, valid)})
    prepared = prepare_publication(baseline, batch).outcome
    final = asyncio.run(save_lessons(baseline, prepared, results))
    assert final.proposals[0].reason == "invalid_filing_topic"
    assert final.proposals[1].disposition == "saved"
    assert malformed.markdown.encode() not in root.read_bytes()
    assert valid.markdown.encode() in root.read_bytes()
    (entry,) = Permissions.read(capture_snapshot(tmp_path)).entries
    assert entry.topic == "Logs"


def test_no_run_directory_scan_for_saving_and_filing(tmp_path, monkeypatch):
    from crewplane.artifacts.memory.organizer import organize_lessons

    path = initialize_memory(tmp_path)
    path.write_bytes(b"".join(f"- Manual rule {i}.\n".encode() for i in range(15)))
    for index in range(4):
        results, _ = save_topic(
            tmp_path, f"rule-{index}", "Checks", f"Check service {index}."
        )
        results.rename(tmp_path / results.name)
        (tmp_path / ".crewplane/execution-stages" / results.name).rename(
            tmp_path / f"stage-{index}"
        )
    iterdir = Path.iterdir

    def reject_scan(directory):
        assert directory not in {
            tmp_path / ".crewplane" / name
            for name in ("execution-results", "execution-stages")
        }
        return iterdir(directory)

    monkeypatch.setattr(Path, "iterdir", reject_scan)
    results, saved = save_topic(tmp_path, "trigger", None, "Keep logs.")
    organized = asyncio.run(organize_lessons(tmp_path, results, saved))
    assert organized.organization_status == "succeeded"
    current = capture_snapshot(tmp_path)
    moved = current.sections_by_path["checks.md"]
    assert len(moved) == 4
    assert all(
        current_permissions(current)[section.identity].topic == "Checks"
        for section in moved
    )
    results, _, batch = retained_run(tmp_path, current, "update")
    update = replacement(
        current, batch, target_body="Check service 2.", path="checks.md"
    )
    changed = asyncio.run(save_lessons(current, update, results))
    assert changed.counts()["updated_count"] == 1
    assert (
        update.proposals[0].markdown.encode()
        in path.with_name("checks.md").read_bytes()
    )


def test_symlinked_old_journal_cannot_revive_a_replaced_lesson(tmp_path):
    results, saved = asyncio.run(save_initial(tmp_path))
    path = Path(saved.proposals[0].intended_path)
    original = path.read_bytes()
    baseline = capture_snapshot(tmp_path)
    directory, stages, batch = retained_run(tmp_path, baseline, "change")
    console = Console(file=io.StringIO())
    pending = prepare_publication(baseline, replacement(baseline, batch)).outcome
    prepared = prepare_delivery(stages, directory, pending, console)
    changed = asyncio.run(save_lessons(baseline, prepared, directory))
    assert changed.counts()["updated_count"] == 1
    finalize_delivery(stages, directory, changed, console)
    (directory / RECEIPT).unlink()
    (directory / JOURNAL).unlink()
    (directory / JOURNAL).symlink_to(results / JOURNAL)
    path.write_bytes(original)
    asyncio.run(save_initial(tmp_path, key="independent"))
    restored = capture_snapshot(tmp_path)
    results, _, batch = retained_run(tmp_path, restored, "retry")
    blocked = asyncio.run(save_lessons(restored, replacement(restored, batch), results))
    assert blocked.proposals[0].disposition == "unsaved"
    assert original.strip() in path.read_bytes()
    results, _, batch = retained_run(tmp_path, restored, "other")
    update = replacement(restored, batch, target_body="lesson about independent.")
    assert (
        asyncio.run(save_lessons(restored, update, results)).counts()["updated_count"]
        == 1
    )


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    "failure",
    ["evidence", pytest.param("late_evidence", marks=pytest.mark.race), "denied", None],
)
@pytest.mark.parametrize("destination", ["checks.md", "../memory/checks.md"])
def test_heading_removal_requires_confirmed_link_removal(
    tmp_path, monkeypatch, reverse, failure, destination
):
    from crewplane.artifacts.memory import writer

    heading = "- Check the logs.\n\n  ### Rollback\n\n  Restore the backup."
    link = f"- Follow [the procedure]({destination}#rollback)."
    other = "- Keep a copy."
    root, topic = save_checks_topic(tmp_path, heading)
    asyncio.run(save_initial(tmp_path, link, key="link"))
    asyncio.run(save_initial(tmp_path, other, key="copy"))
    baseline = capture_snapshot(tmp_path)
    results, _, batch = retained_run(tmp_path, baseline, "change")
    decisions = [
        (link, "- Follow the deployment guide.", root),
        (other, "- Archive the output.", root),
        (heading, "- Inspect logs only.", topic),
    ]
    proposals = []
    for index, (old, new, target) in enumerate(decisions):
        source = results / f"{index}.md"
        decision = replacement_decision(old, new)
        source.write_bytes(decision.encode())
        item = evidence_receipt(decision).model_copy(
            update={"source_locator": str(source)}
        )
        update = replacement(baseline, batch, item, old, new, target.name)
        proposals.append(
            update.proposals[0].model_copy(update={"proposal_id": str(index) * 64})
        )
    if reverse:
        proposals.reverse()
    prepared = prepare_publication(
        baseline, batch.model_copy(update={"proposals": tuple(proposals)})
    ).outcome
    assert len(prepared.writes) == 2
    if failure == "evidence":
        (results / "1.md").unlink()
    publish = writer.publish_operation

    def check_prefix(fd, snapshot, operation, *args):
        if operation.path == root.name and failure == "denied":
            raise PermissionError
        if operation.path == root.name and failure == "late_evidence":
            (results / "1.md").unlink()
        if operation.path == topic.name:
            assert b"#rollback" not in root.read_bytes()
        publish(fd, snapshot, operation, *args)

    monkeypatch.setattr(writer, "publish_operation", check_prefix)
    final = asyncio.run(save_lessons(baseline, prepared, results))
    assert final.counts()["updated_count"] == (0 if failure else 3)
    assert (b"### Rollback" in topic.read_bytes()) == bool(failure)
    assert (b"#rollback" in root.read_bytes()) == bool(failure)


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    "failure",
    [None, "evidence", pytest.param("late_evidence", marks=pytest.mark.race), "denied"],
)
@pytest.mark.parametrize(
    "link, existing",
    [
        ("- Follow [the procedure](checks.md#rollback).", b""),
        ("- Follow [the procedure](../memory/checks.md#rollback).", b""),
        ('- Follow <a href="checks.md#rollback">the procedure</a>.', b""),
        ('- Follow <a href=" checks.md#rollback ">the procedure</a>.', b""),
        ("- Follow [the procedure](checks.md#rollback).", b'<input name="rollback">'),
    ],
)
def test_new_link_requires_confirmed_heading(
    tmp_path, monkeypatch, reverse, failure, link, existing
):
    from crewplane.artifacts.memory import writer

    old = "- Inspect the logs."
    heading = "- Check the logs.\n\n  ### Rollback\n\n  Restore the backup."
    root, topic = save_checks_topic(tmp_path, old)
    if existing:
        topic.write_bytes(topic.read_bytes() + b"\n" + existing + b"\n")
    baseline = capture_snapshot(tmp_path)
    results, _, batch = retained_run(tmp_path, baseline, "change")
    item = authority(tmp_path, replacement_decision(old, heading))
    update = replacement(baseline, batch, item, old, heading, topic.name).proposals[0]
    add = batch.proposals[0].model_copy(
        update={"proposal_id": "a" * 64, "markdown": link}
    )
    proposals = (update, add) if reverse else (add, update)
    prepared = prepare_publication(
        baseline, batch.model_copy(update={"proposals": proposals})
    ).outcome
    assert len(prepared.writes) == 2
    if failure == "evidence":
        Path(item.source_locator).unlink()
    publish = writer.publish_operation

    def check_prefix(fd, snapshot, operation, *args):
        if operation.path == topic.name:
            if failure == "denied":
                raise PermissionError
            if failure == "late_evidence":
                Path(item.source_locator).unlink()
        else:
            assert b"### Rollback" in topic.read_bytes()
        publish(fd, snapshot, operation, *args)

    monkeypatch.setattr(writer, "publish_operation", check_prefix)
    final = asyncio.run(save_lessons(baseline, prepared, results))
    assert final.counts()["saved_count"] == (0 if failure else 2)
    assert (b"### Rollback" in topic.read_bytes()) == (failure is None)
    assert (b"#rollback" in root.read_bytes()) == (failure is None)


@pytest.mark.parametrize("deny_heading", [False, True])
def test_removing_an_old_link_cannot_mask_a_new_dependency(
    tmp_path, monkeypatch, deny_heading
):
    from crewplane.artifacts.memory import writer

    initialize_memory(tmp_path).with_name("checks.md").write_bytes(b"# Rollback\n")
    link = "- Consult the [old manual](checks.md#rollback)."
    asyncio.run(save_initial(tmp_path, link, key="manual"))
    old = "- Inspect the logs."
    root, topic = save_checks_topic(tmp_path, old)
    heading = "- Check the logs.\n\n  ### Rollback\n\n  Restore the backup."
    addition = "- During outages [restore service](checks.md#rollback)."
    baseline = capture_snapshot(tmp_path)
    results, _, batch = retained_run(tmp_path, baseline, "change")
    proposals = [batch.proposals[0].model_copy(update={"markdown": addition})]
    for index, (before, after, path) in enumerate(
        [(link, "- Read the printed manual.", root), (old, heading, topic)]
    ):
        decision = replacement_decision(before, after)
        source = results / f"{index}.md"
        source.write_bytes(decision.encode())
        item = evidence_receipt(decision).model_copy(
            update={"source_locator": str(source)}
        )
        update = replacement(baseline, batch, item, before, after, path.name)
        proposals.append(
            update.proposals[0].model_copy(update={"proposal_id": str(index) * 64})
        )
    prepared = prepare_publication(
        baseline, batch.model_copy(update={"proposals": tuple(proposals)})
    ).outcome
    assert len(prepared.writes) == 2
    publish = writer.publish_operation

    def deny_prerequisite(fd, snapshot, operation, *args):
        if operation.path == topic.name and deny_heading:
            raise PermissionError
        if operation.path == root.name:
            assert b"### Rollback" in topic.read_bytes()
        publish(fd, snapshot, operation, *args)

    monkeypatch.setattr(writer, "publish_operation", deny_prerequisite)
    final = asyncio.run(save_lessons(baseline, prepared, results))
    assert final.counts()["saved_count"] == (0 if deny_heading else 3)
    assert (addition.encode() in root.read_bytes()) != deny_heading
    assert (link.encode() in root.read_bytes()) == deny_heading


@pytest.mark.parametrize(
    "link, allowed",
    [
        ("[Undo](checks.md#rollback)", False),
        ("[Undo](../memory/checks.md#rollback)", False),
        ('<a href="topics/checks.md#rollback">Undo</a>', False),
        ("[Undo](../outside/checks.md#rollback)", True),
        ("[Log](../outside/viewer.html#%FF)", True),
        ('<a href="viewer.html#%FF">Log</a>', True),
        ("[Log](../outside/checks.md#%FF)", True),
        ("[Log](../outside/log%FF.txt#line)", True),
        ('<a href="log%FF.txt#line">Log</a>', True),
        ("[Log](../outside/log%FF.md#line)", True),
        ("[Log](../out%FFside/log.md#line)", True),
        ("[Undo](missing%FF.md#rollback)", False),
        ("[Undo](../memory/missing%FF.md#rollback)", False),
        ("[Undo](MEMORY.md#%FF)", False),
    ],
)
def test_new_fragment_link_requires_a_memory_file(tmp_path, link, allowed):
    root = initialize_memory(tmp_path)
    original = b"- Old [missing](absent.md#missing).\n"
    root.write_bytes(original)
    baseline = capture_snapshot(tmp_path)
    results, _, batch = retained_run(tmp_path, baseline)
    lesson = f"- Follow {link}."
    proposal = batch.proposals[0].model_copy(update={"markdown": lesson})
    pending = batch.model_copy(update={"proposals": (proposal,)})

    final = asyncio.run(save_lessons(baseline, pending, results))

    if allowed:
        assert final.proposals[0].disposition == "saved"
        assert lesson.encode() in root.read_bytes()
    else:
        assert final.proposals[0].reason == "missing_or_unsafe_link_target"
        assert root.read_bytes() == original


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "fragment, competing, collision",
    [
        ("rollback", ' <span id="rollback">here</span>.', True),
        ("rollback", "\n\n  ### Rollback", True),
        ("rollback-1", "\n\n  ### Rollback\n\n  ### Rollback", True),
        ("rollback-1", "\n\n  ### Rollback", False),
    ],
)
def test_new_fragment_requires_one_anchor_in_combined_revision(
    tmp_path, reverse, fragment, competing, collision
):
    root = initialize_memory(tmp_path)
    baseline = capture_snapshot(tmp_path)
    results, _, batch = retained_run(tmp_path, baseline)
    linked = f'- Undo <a name="{fragment}"></a> [changes](#{fragment}).'
    other = "- Inspect logs." + competing
    independent = "- Keep a backup."
    rules = [linked, other, independent]
    if reverse:
        rules.reverse()
    proposals = tuple(
        batch.proposals[0].model_copy(
            update={"proposal_id": str(index) * 64, "markdown": rule}
        )
        for index, rule in enumerate(rules)
    )
    pending = batch.model_copy(update={"proposals": proposals})

    final = asyncio.run(save_lessons(baseline, pending, results))

    content = root.read_bytes()
    assert independent.encode() in content
    assert sum(rule.encode() in content for rule in (linked, other)) == (
        1 if collision else 2
    )
    assert final.counts()["saved_count"] == (2 if collision else 3)
    for proposal in final.proposals:
        if proposal.markdown.encode() not in content:
            assert proposal.reason == "missing_or_unsafe_link_target"


@pytest.mark.parametrize(
    "fragment, allowed",
    [
        ("rollback", False),
        ("restore", True),
        ("restore-1", True),
        ("explicit", True),
        ("named", True),
        ("shared", True),
        ("control", True),
    ],
)
def test_new_reference_checks_corpus_anchors_without_rejecting_old_links(
    tmp_path, fragment, allowed
):
    root = initialize_memory(tmp_path)
    root.write_bytes(b"- Old [missing](ops+jobs.md#missing).\n")
    root.with_name("ops+jobs.md").write_bytes(
        b'# Restore\n\n# Restore\n\n<a id="explicit"></a>\n'
        b'<a name="named"></a>\n<input id="control">\n'
        b'<a id="shared" name="shared"></a>\n'
    )
    baseline = capture_snapshot(tmp_path)
    results, _, batch = retained_run(tmp_path, baseline)
    lesson = f"- Follow [the procedure][ops].\n\n  [ops]: ops+jobs.md#{fragment}"
    proposal = batch.proposals[0].model_copy(update={"markdown": lesson})
    final = asyncio.run(
        save_lessons(
            baseline, batch.model_copy(update={"proposals": (proposal,)}), results
        )
    )
    assert final.counts()["saved_count"] == int(allowed)
    assert (lesson.encode() in root.read_bytes()) == allowed
    if not allowed:
        assert final.proposals[0].reason == "missing_or_unsafe_link_target"
        assert "Reason: missing or unsafe link target" in render_learning(final)


@pytest.mark.race
@pytest.mark.parametrize("deny_retirement", [False, True])
def test_interrupted_filing_retires_unrelated_topic(
    tmp_path, monkeypatch, deny_retirement
):
    from unittest.mock import Mock

    from crewplane.artifacts.memory import organizer, permissions

    rule = "- Run smoke tests."
    root, topic = save_release_rule(tmp_path, rule)
    original = topic.read_bytes()
    destination = root.with_name("checks.md")
    destination.write_bytes(b"# Checks\n")
    results, saved = save_topic(tmp_path, "checks", "Checks", "Inspect the logs.")
    publish = organizer.publish_operation

    def interrupt_removal(fd, snapshot, operation, *args):
        if operation.stage == "remove":
            topic.unlink()
            if deny_retirement:
                monkeypatch.setattr(
                    permissions,
                    "guarded_write_bytes",
                    Mock(side_effect=PermissionError),
                )
        publish(fd, snapshot, operation, *args)

    monkeypatch.setattr(organizer, "publish_operation", interrupt_removal)
    report = asyncio.run(organizer.organize_lessons(tmp_path, results, saved))
    assert not topic.exists()
    assert report.counts()["saved_count"] == 1
    assert report.organization_status == "unconfirmed"
    assert report.permission_issue == "interrupted"
    for path in (root, destination):
        assert b"Inspect the logs." in path.read_bytes()
        assert f".crewplane/memory/{path.name}" in report.organization_reason
    assert report.permission_retirement_failed is deny_retirement
    if deny_retirement:
        assert "could not retire old permissions" in render_learning(report)
        assert len(Permissions.read(capture_snapshot(tmp_path)).entries) == 1
        return
    assert_restored_topic_blocked(tmp_path, topic, original, rule)
    assert not Permissions.read(capture_snapshot(tmp_path)).entries


@pytest.mark.parametrize(
    "failure",
    [
        "denied",
        pytest.param("disabled", marks=pytest.mark.race),
        pytest.param("renamed", marks=pytest.mark.race),
        pytest.param("ambiguous", marks=pytest.mark.race),
    ],
)
def test_interrupted_filing_after_unrelated_update_identifies_both_files(
    tmp_path, monkeypatch, failure
):
    from crewplane.artifacts.memory import organizer

    old = "- Inspect the logs."
    root, checks = save_checks_topic(tmp_path, old)
    earlier = "Verify release signatures."
    save_topic(tmp_path, "release", "Release", earlier)
    destination = root.with_name("release.md")
    destination.write_bytes(b"# Release\n")
    baseline = capture_snapshot(tmp_path)
    results, _, batch = retained_run(tmp_path, baseline, "update")
    update = replacement(baseline, batch, target_body=old, path=checks.name)
    saved = asyncio.run(save_lessons(baseline, update, results))
    publish = organizer.publish_operation
    enabled = True

    def interrupt_removal(fd, snapshot, operation, *args):
        nonlocal enabled
        if operation.stage == "remove":
            if failure == "denied":
                raise PermissionError
            if failure == "disabled":
                enabled = False
            else:
                renamed = destination.rename(root.with_name("manual.md"))
                if failure == "ambiguous":
                    root.with_name("other.md").write_bytes(renamed.read_bytes())
        publish(fd, snapshot, operation, *args)

    monkeypatch.setattr(organizer, "publish_operation", interrupt_removal)
    report = asyncio.run(
        organizer.organize_lessons(tmp_path, results, saved, lambda: enabled)
    )
    if failure == "disabled":
        assert "disabled" in report.organization_reason
    assert report.counts()["updated_count"] == 1
    assert report.proposals[0].actual_paths == (str(checks),)
    assert report.organization_status == "unconfirmed"
    copied = (
        root.with_name("manual.md")
        if failure in {"renamed", "ambiguous"}
        else destination
    )
    for path in (root, copied):
        assert earlier.encode() in path.read_bytes()
    expected = copied if failure == "renamed" else destination
    for path in (root, expected):
        assert f".crewplane/memory/{path.name}" in report.organization_reason
    if failure == "renamed":
        assert destination.name not in report.organization_reason
    if failure == "ambiguous":
        assert "manual.md" not in report.organization_reason


@pytest.mark.parametrize("order", ["abc", "acb", "bac", "bca", "cab", "cba"])
def test_excluded_revisions_keep_their_own_reason(tmp_path, monkeypatch, order):
    from crewplane.artifacts.memory.organizer import organize_lessons

    small = "- Keep the audit log."
    large = "- Preserve the audit log. " + "Keep a backup. " * 40 + "Verify."
    heading = "- Check the logs.\n\n  ### Rollback\n\n  Restore the backup."
    root, topic = save_checks_topic(tmp_path, small)
    other = root.with_name("deploy.md")
    other.write_bytes(b"# Deploy\n")
    results, saved = asyncio.run(
        save_initial(tmp_path, heading, topic="Deploy", key="deploy")
    )
    asyncio.run(organize_lessons(tmp_path, results, saved))
    root.with_name("guide.md").write_bytes(b"- See [rollback](deploy.md#rollback).\n")
    baseline = capture_snapshot(tmp_path)
    monkeypatch.setattr(
        publication_io, "SOURCE_LIMIT", sum(len(f.data) for f in baseline.files) + 100
    )
    results, _, batch = retained_run(tmp_path, baseline, "mixed")
    revised = "- Read only the logs."
    item = authority(
        tmp_path,
        replacement_decision(small, large)
        + "\n"
        + replacement_decision(heading, revised),
    )
    proposals = {
        "a": replacement(baseline, batch, item, small, large, topic.name).proposals[0],
        "b": replacement(baseline, batch, item, heading, revised, other.name).proposals[
            0
        ],
        "c": batch.proposals[0],
    }
    ordered = tuple(
        proposals[key].model_copy(update={"proposal_id": key * 64}) for key in order
    )
    final = asyncio.run(
        save_lessons(baseline, batch.model_copy(update={"proposals": ordered}), results)
    )
    by_key = {p.proposal_id[0]: p for p in final.proposals}
    assert by_key["a"].reason == "capacity_limit"
    assert by_key["b"].reason == "missing_or_unsafe_link_target"
    assert by_key["c"].disposition == "saved"


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("spare", [2, 5])
def test_combined_file_checks_both_budgets(tmp_path, monkeypatch, reverse, spare):
    from crewplane.core.memory.sections import SectionBudget

    first = "- Read [rollback steps](./undo.md) before deployment."
    second = "- Check the logs before each release."
    _, saved = asyncio.run(save_initial(tmp_path, first))
    asyncio.run(save_initial(tmp_path, second, key="logs"))
    root = Path(saved.proposals[0].intended_path)
    baseline = capture_snapshot(tmp_path)
    budget = SectionBudget()
    section_markdown(root.name, root.read_bytes(), budget)
    limit = SectionBudget().remaining - budget.remaining + spare
    monkeypatch.setattr(publication_io, "SectionBudget", lambda: SectionBudget(limit))
    monkeypatch.setattr(publication_io, "SOURCE_LIMIT", len(root.read_bytes()) + spare)
    results, prepared = prepare_two_replacements(
        baseline,
        first,
        "- Read the complete rollback procedure before each deployment.",
        second,
        "- Check [logs](./check.md) now.",
        root.name,
        reverse,
    )
    final = asyncio.run(save_lessons(baseline, prepared, results))
    assert final.counts()["updated_count"] == (2 if spare == 5 else 0)
    assert len(final.writes) == int(spare == 5)
    assert len(root.read_bytes()) <= publication_io.SOURCE_LIMIT
    section_markdown(root.name, root.read_bytes(), SectionBudget(limit))


@pytest.mark.parametrize("reverse", [True, False])
def test_combined_edits_keep_unrelated_linked_headings_despite_line_shifts(
    tmp_path, reverse
):
    first = "- Check the logs.\n\n  ### Setup\n\n  Prepare."
    second = "- Keep the release notes."
    _, saved = asyncio.run(save_initial(tmp_path, first))
    asyncio.run(save_initial(tmp_path, second, key="second"))
    root = Path(saved.proposals[0].intended_path)
    root.write_bytes(root.read_bytes() + b"\n### Rollback\n\n- Restore the backup.\n")
    root.with_name("guide.md").write_bytes(b"- See [undo](MEMORY.md#rollback).\n")
    baseline = capture_snapshot(tmp_path)
    results, prepared = prepare_two_replacements(
        baseline,
        first,
        "- Inspect service logs.",
        second,
        "- Keep release notes.\n  Retain for one month.",
        root.name,
        reverse,
    )
    final = asyncio.run(save_lessons(baseline, prepared, results))
    assert final.counts()["updated_count"] == 2
    assert b"### Rollback\n\n- Restore the backup." in root.read_bytes()
    assert b"### Setup" not in root.read_bytes()


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("same_file", [True, False])
def test_shrinking_replacement_frees_source_capacity_in_either_order(
    tmp_path, monkeypatch, reverse, same_file
):

    topic_rule = "- Check the lease.\n  " + "Keep the backup. " * 8 + "Verify."
    if same_file:
        _, saved = asyncio.run(save_initial(tmp_path, topic_rule))
        root = topic = Path(saved.proposals[0].intended_path)
    else:
        root, topic = save_checks_topic(tmp_path, topic_rule)
    root_rule = "- Keep logs."
    new_root = "- Preserve the release logs until the next complete deployment."
    asyncio.run(save_initial(tmp_path, root_rule, key="logs"))
    baseline = capture_snapshot(tmp_path)
    monkeypatch.setattr(
        publication_io, "SOURCE_LIMIT", sum(len(f.data) for f in baseline.files) + 10
    )
    results, prepared = prepare_two_replacements(
        baseline, root_rule, new_root, topic_rule, "- Verify.", topic.name, reverse
    )

    final = asyncio.run(save_lessons(baseline, prepared, results))

    assert final.counts()["updated_count"] == 2
    assert new_root.encode() in root.read_bytes()
    assert b"- Verify." in topic.read_bytes()


@pytest.mark.parametrize("failure", ["interrupt", "reject", None])
def test_intermediate_publication_respects_expanded_budget(
    tmp_path, monkeypatch, failure
):
    from crewplane.artifacts.memory import writer
    from crewplane.core.memory.sections import SectionBudget

    topic_rule = "- Check the logs before each release."
    new_topic = "- Check [logs](./check.md) now."
    root_rule = "- Read [rollback steps](./undo.md) before deployment."
    new_root = "- Read the complete rollback procedure before each deployment."
    root, topic = save_checks_topic(tmp_path, topic_rule)
    asyncio.run(save_initial(tmp_path, root_rule, key="rollback"))
    baseline = capture_snapshot(tmp_path)
    budget = SectionBudget()
    for file in baseline.files:
        section_markdown(file.path, file.data, budget)
    limit = SectionBudget().remaining - budget.remaining
    monkeypatch.setattr(publication_io, "SectionBudget", lambda: SectionBudget(limit))
    results, prepared = prepare_two_replacements(
        baseline, root_rule, new_root, topic_rule, new_topic, topic.name, False
    )
    assert len(prepared.writes) == 2
    if failure == "reject":
        prepared = prepared.model_copy(
            update={"writes": tuple(w for w in prepared.writes if w.path != root.name)}
        )
    elif failure == "interrupt":
        publish = writer.publish_operation

        def interrupt_after_write(*args):
            publish(*args)
            raise OSError("Interrupted before the second publication.")

        monkeypatch.setattr(writer, "publish_operation", interrupt_after_write)

    final = asyncio.run(save_lessons(baseline, prepared, results))

    remaining = SectionBudget(limit)
    for file in capture_snapshot(tmp_path).files:
        section_markdown(file.path, file.data, remaining)
    if failure == "reject":
        assert [p.reason for p in final.proposals] == [
            "prepared_file_changed",
            "capacity_limit",
        ]
        assert capture_snapshot(tmp_path).manifest == baseline.manifest
    else:
        assert new_root.encode() in root.read_bytes()
        expected = topic_rule if failure else new_topic
        assert expected.encode() in topic.read_bytes()
        assert final.counts()["updated_count"] == (1 if failure else 2)


@pytest.mark.parametrize("retain_shrink", [True, False])
def test_mixed_publication_stays_within_source_limit(
    tmp_path, monkeypatch, retain_shrink
):
    from crewplane.artifacts.memory import lesson_append, snapshot

    rule = "- Check the lease. " + "Keep the backup. " * 8 + "Verify."
    root, topic = save_checks_topic(tmp_path, rule)
    baseline = capture_snapshot(tmp_path)
    limit = sum(len(file.data) for file in baseline.files) + 10
    for module in (snapshot, publication_io, lesson_append):
        monkeypatch.setattr(module, "SOURCE_LIMIT", limit)
    results, _, outcome = retained_run(tmp_path, baseline, "mixed")
    pending = replacement(
        baseline, outcome, target_body=rule, markdown="- Verify.", path=topic.name
    )
    addition = outcome.proposals[0].model_copy(
        update={"proposal_id": "e" * 64, "markdown": "- Preserve the release logs."}
    )
    mixed = pending.model_copy(update={"proposals": (*pending.proposals, addition)})

    prepared = prepare_publication(baseline, mixed).outcome
    if not retain_shrink:
        # A changed topic write no longer matches the retained preparation.
        prepared = prepared.model_copy(
            update={"writes": tuple(w for w in prepared.writes if w.path != topic.name)}
        )
    final = asyncio.run(save_lessons(baseline, prepared, results))

    if not retain_shrink:
        assert [p.reason for p in final.proposals] == [
            "prepared_file_changed",
            "capacity_limit",
        ]
        assert capture_snapshot(tmp_path).manifest == baseline.manifest
        return
    assert [p.disposition for p in final.proposals] == ["saved", "saved"]
    assert b"- Verify." in topic.read_bytes()
    assert addition.markdown.encode() in root.read_bytes()
    assert sum(len(file.data) for file in capture_snapshot(tmp_path).files) <= limit


@pytest.mark.parametrize(
    ("root_padding", "interruption"),
    [
        pytest.param(0, None, id="small-root"),
        pytest.param(0, "append_readback", id="append-confirmed-before-topic-update"),
        pytest.param(
            0,
            "lost_authority",
            marks=pytest.mark.race,
            id="independent-append-after-proof-loss",
        ),
        pytest.param(
            0,
            "late_authority",
            marks=pytest.mark.race,
            id="independent-append-after-revocation",
        ),
        pytest.param(30_000, None, id="large-root"),
        pytest.param(0, "remove", id="small-root-removal-interrupted"),
        pytest.param(30_000, "remove", id="large-root-removal-interrupted"),
        pytest.param(
            0, "publish", marks=pytest.mark.race, id="publication-interrupted"
        ),
        pytest.param(0, "rename", marks=pytest.mark.race, id="confirmed-topic-renamed"),
        pytest.param(
            0,
            "concurrent_edit",
            marks=pytest.mark.race,
            id="edit-after-first-publication",
        ),
    ],
)
def test_mixed_publication_tracks_confirmed_locations_and_ownership(
    tmp_path, monkeypatch, root_padding, interruption
):
    from crewplane.artifacts.memory import organizer, writer
    from crewplane.artifacts.memory.organizer import organize_lessons

    console = Console(file=io.StringIO())

    async def publish(snapshot, outcome, results, stages):
        outcome = bind_permissions(snapshot, outcome)
        prepared = prepare_publication(snapshot, outcome).outcome
        prepared = prepare_delivery(stages, results, prepared, console)
        saved = await save_lessons(snapshot, prepared, results)
        organized = await organize_lessons(tmp_path, results, saved)
        return finalize_delivery(stages, results, organized, console)

    async def scenario():
        root = initialize_memory(tmp_path)
        topic = root.with_name(
            "architecture.md"
            if interruption == "append_readback"
            else "ARCHITECTURE.md"
        )
        topic.write_bytes(b"# Architecture\n")
        initial = "- Use one check."
        results, saved = await save_initial(tmp_path, initial, topic="Architecture")
        stages = Path(saved.summary_path).parent.parent
        organized = await organize_lessons(tmp_path, results, saved)
        finalize_delivery(stages, results, organized, console)
        assert organized.proposals[0].actual_paths == (str(topic),)

        if root_padding:
            root.write_bytes(
                root.read_bytes() + b"\n- Background: " + b"x" * root_padding + b"\n"
            )
        baseline = capture_snapshot(tmp_path)
        results, stages, outcome = retained_run(tmp_path, baseline, "mixed")
        target = next(
            section
            for section in section_markdown(topic.name, topic.read_bytes())
            if section.markdown == initial
        )
        decision = authority(
            tmp_path,
            replacement_decision(initial, initial.replace("one check", "two checks")),
        )
        update = outcome.proposals[0].model_copy(
            update={
                "title": "initial",
                "operation": "update",
                "target": SectionRevision.capture(target),
                "intended_path": str(topic),
                "markdown": initial.replace("one check", "two checks"),
                "topic": "Architecture",
                "comparison": LessonComparison(
                    decision="replace",
                    section_ids=(target.identity,),
                    authority_evidence_id=decision.evidence_id,
                    authority_quote=decision.excerpt,
                ),
                "evidence": (decision.binding(),),
            }
        )
        addition = outcome.proposals[0].model_copy(
            update={
                "proposal_id": "e" * 64,
                "title": "Release signature",
                "markdown": "- Verify the release signature.",
                "topic": "Architecture",
            }
        )
        outcome = outcome.model_copy(update={"proposals": (update, addition)})
        if interruption in {"lost_authority", "late_authority"}:
            prepared = prepare_publication(
                baseline, bind_permissions(baseline, outcome)
            ).outcome
            assert {w.path for w in prepared.writes} == {topic.name, root.name}
            prepared = prepare_delivery(stages, results, prepared, console)
            if interruption == "lost_authority":
                Path(decision.source_locator).unlink()
            else:
                publish_markdown = writer.publish_operation

                def lose_authority(fd, snapshot, operation, *args):
                    if operation.path == topic.name:
                        Path(decision.source_locator).unlink()
                    publish_markdown(fd, snapshot, operation, *args)

                monkeypatch.setattr(writer, "publish_operation", lose_authority)
            final = await save_lessons(baseline, prepared, results)
            assert [(p.disposition, p.reason) for p in final.proposals] == [
                ("unsaved", "replacement_proof_or_scope_changed"),
                ("saved", "readback_confirmed"),
            ]
            assert (
                addition.markdown in root.read_text() and initial in topic.read_text()
            )
            assert [op.path for op in read_journal(results).operations] == [root.name]
            return
        if interruption in {"rename", "concurrent_edit"}:
            destination = topic.with_name("renamed.md")
            journal_writer = writer.write_journal
            journal_revisions = []

            def change_after_first_save(directory, journal):
                journal_writer(directory, journal)
                if journal.operations[0].observed and not journal_revisions:
                    journal_revisions.append(journal)
                    if interruption == "rename":
                        topic.rename(destination)
                    else:
                        root.write_bytes(root.read_bytes() + b"\n- Keep this.\n")

            monkeypatch.setattr(writer, "write_journal", change_after_first_save)
            final = await publish_learning_outcome(
                tmp_path,
                stages,
                results,
                bind_permissions(baseline, outcome),
                baseline,
                console,
                None,
            )
            assert journal_revisions
            confirmed = destination if interruption == "rename" else topic
            assert final.proposals[0].disposition == "saved"
            assert final.proposals[0].actual_paths == (str(confirmed),)
            assert "Use two checks." in confirmed.read_text()
            assert "Verify the release signature." not in root.read_text()
            assert read_outcome(results) == final
            if interruption == "concurrent_edit":
                assert final.proposals[1].reason == "source_changed"
                assert "Keep this." in root.read_text()
                assert final.baseline_id == read_journal(results).baseline_id
            return
        if interruption == "append_readback":
            prepared = prepare_publication(
                baseline, bind_permissions(baseline, outcome)
            )

            def fail_readback(project, path, limit):
                del limit
                assert project == tmp_path and path == f".crewplane/memory/{root.name}"
                raise OSError("Readback interrupted after the append.")

            monkeypatch.setattr(publication_io, "read_contained_bytes", fail_readback)
            final = await save_lessons(baseline, prepared.outcome, results)
            assert root.read_bytes() == prepared.payloads[root.name]
            assert initial in topic.read_text()
            assert final.proposals[0].reason == "publication_not_attempted"
            assert final.proposals[1].disposition == "saved"
            return
        if interruption == "publish":
            prepared = prepare_publication(
                baseline, bind_permissions(baseline, outcome)
            )

            def fail_first_publication(directory_fd, name, data, replace, guard):
                del directory_fd, data, replace, guard
                assert name == topic.name
                root.write_bytes(prepared.payloads[root.name])
                raise PermissionError("Publication denied before replacement.")

            monkeypatch.setattr(
                publication_io, "guarded_write_bytes", fail_first_publication
            )
            outcome = await save_lessons(baseline, prepared.outcome, results)
            assert outcome.counts()["saved_count"] == 0
            assert outcome.proposals[0].reason == "permission_denied"
            assert outcome.proposals[1].disposition == "unsaved"
            assert outcome.proposals[1].reason == "publication_not_attempted"
            assert root.read_bytes() == prepared.payloads[root.name]
            assert "Use one check." in topic.read_text()
            return
        if interruption == "remove":
            publish_operation = organizer.publish_operation

            def interrupt_source_removal(fd, snapshot, operation, data, observed):
                if operation.stage == "remove":
                    raise PermissionError("Source removal denied.")
                return publish_operation(fd, snapshot, operation, data, observed)

            monkeypatch.setattr(
                organizer, "publish_operation", interrupt_source_removal
            )
        outcome = await publish(baseline, outcome, results, stages)
        if interruption == "remove":
            assert outcome.organization_status == "unconfirmed"
            assert outcome.proposals[0].actual_paths == (str(topic),)
            assert set(outcome.proposals[1].actual_paths) == {str(root), str(topic)}
            assert "Verify the release signature." in root.read_text()
            assert "Verify the release signature." in topic.read_text()
            assert read_outcome(results) == outcome
            return
        assert outcome.organization_status == "succeeded"
        assert all(p.actual_paths == (str(topic),) for p in outcome.proposals)
        assert "Verify the release signature." not in root.read_text()
        assert "Verify the release signature." in topic.read_text()
        assert read_outcome(results) == outcome
        assert "<!-- crewplane:topics -->" not in topic.read_text()

        baseline = capture_snapshot(tmp_path)
        target = next(
            section
            for section in section_markdown(topic.name, topic.read_bytes())
            if section.markdown == addition.markdown
        )
        results, stages, followup = retained_run(tmp_path, baseline, "followup")
        revised = "- Verify the release signature and signing identity."
        proof = authority(tmp_path, replacement_decision(target.content, revised))
        replacement = update.model_copy(
            update={
                "proposal_id": followup.proposals[0].proposal_id,
                "title": addition.title,
                "markdown": revised,
                "evidence": (proof.binding(),),
                "target": SectionRevision.capture(target),
                "comparison": update.comparison.model_copy(
                    update={
                        "section_ids": (target.identity,),
                        "authority_quote": proof.quote,
                    }
                ),
            }
        )
        followup = await publish(
            baseline,
            followup.model_copy(update={"proposals": (replacement,)}),
            results,
            stages,
        )
        assert followup.counts()["updated_count"] == 1
        assert "Verify the release signature and signing identity." in topic.read_text()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("filing", "history"),
    [
        ("same-run", "repaired"),
        ("later-run", "repaired"),
        ("same-run", "restored"),
        ("later-run", "restored"),
        ("later-run", "reordered"),
        ("later-run", "reordered_without_receipt"),
        ("later-run", "receipt_only"),
        ("same-run", "relearned"),
        ("later-run", "relearned"),
        ("later-run", "archived"),
    ],
)
def test_owned_update_survives_organizer_link_repair(tmp_path, filing, history):
    from crewplane.artifacts.memory.organizer import organize_lessons
    from crewplane.artifacts.memory.publication_recovery import reconcile_append

    async def scenario():
        root = initialize_memory(tmp_path)
        await save_initial(
            tmp_path,
            "- Drain the queue.\n\n  ## Queue handshake\n\n  Verify the lease.",
            topic="Queues",
            key="handshake",
        )
        root.write_bytes(
            root.read_bytes() + b"\n- Read the [handshake](#queue-handshake).\n"
        )
        topic = root.with_name("queues.md")
        topic.write_bytes(b"# Queues\n")
        rule = "- Use one check. See [queues](#queue-handshake)."
        if history in {"relearned", "archived"}:
            before = root.read_bytes()
            await save_initial(tmp_path, rule, key="original")
            root.write_bytes(before)
        results, initial = await save_initial(tmp_path, rule)
        rule_results = results
        console = Console(file=io.StringIO())
        if filing == "later-run":
            baseline = capture_snapshot(tmp_path)
            results, stages, later = retained_run(tmp_path, baseline, "later")
            pending = prepare_delivery(
                stages, results, prepare_publication(baseline, later).outcome, console
            )
            initial = await save_lessons(baseline, pending, results)
        organized = await organize_lessons(tmp_path, results, initial)
        finalized = finalize_delivery(
            Path(initial.summary_path).parent.parent, results, organized, console
        )
        assert organized.organization_status == "succeeded"
        assert organized.proposals[0].actual_paths == (str(root),)
        assert b"[queues](queues.md#queue-handshake)" in root.read_bytes()
        assert b"Drain the queue." in topic.read_bytes()
        if filing == "same-run":
            repaired_link = f"[queues](<{topic}#queue-handshake>)"
            assert repaired_link in console.file.getvalue()
            assert (
                "[queues](<../../../memory/queues.md#queue-handshake>)"
                in Path(finalized.summary_path).read_text()
            )
            receipt = read_outcome(results)
            assert "[queues](#queue-handshake)" in receipt.proposals[0].markdown
            assert repaired_link in render_learning(receipt)
            recovered = reconcile_append(initial, tmp_path, read_journal(results))
            assert repaired_link in render_learning(recovered)

        if history == "archived":
            rule_results.rename(tmp_path / "archived")
        if history == "receipt_only":
            (results / JOURNAL).unlink()
        if history.startswith("reordered"):
            restored_at = (results / JOURNAL).stat().st_mtime_ns + 2_000_000_000
            os.utime(rule_results / JOURNAL, ns=(restored_at, restored_at))
            if history == "reordered_without_receipt":
                (results / RECEIPT).unlink()
        restore_link = history != "repaired"
        if restore_link:
            root.write_bytes(
                root.read_bytes().replace(
                    b"[queues](queues.md#queue-handshake)",
                    b"[queues](#queue-handshake)",
                )
            )
        before = root.read_bytes()
        baseline = capture_snapshot(tmp_path)
        manual = next(
            section
            for section in section_markdown(root.name, before)
            if section.markdown.startswith("- Read the [handshake]")
        )
        assert manual.identity not in current_permissions(baseline)
        results, stages, outcome = retained_run(tmp_path, baseline, "after-repair")
        proposed = replacement(baseline, outcome, target_body="Use one check.")
        pending = prepare_delivery(
            stages, results, prepare_publication(baseline, proposed).outcome, console
        )
        saved = await save_lessons(baseline, pending, results)
        final = finalize_delivery(stages, results, saved, console)

        if restore_link:
            assert final.proposals[0].reason == "replacement_permission_unavailable"
            assert final.counts()["manual_action_count"] == 1
            assert root.read_bytes() == before
            assert read_outcome(results) == final
            return
        assert final.counts()["updated_count"] == 1
        assert final.counts()["manual_action_count"] == 0
        assert final.proposals[0].actual_paths == (str(root),)
        assert b"Use two checks." in root.read_bytes()
        assert b"Use one check." not in root.read_bytes()
        assert read_outcome(results) == final

    asyncio.run(scenario())


@pytest.mark.parametrize("mutation", ["deleted", "edited", "disabled"])
def test_prepared_replacement_never_appends_after_target_change(tmp_path, mutation):
    async def scenario():
        await save_initial(tmp_path)
        baseline = capture_snapshot(tmp_path)
        results, stages, outcome = retained_run(tmp_path, baseline, "replace-later")
        proposed = replacement(baseline, outcome)
        prepared = prepare_delivery(
            stages,
            results,
            prepare_publication(baseline, proposed).outcome,
            Console(file=io.StringIO()),
        )
        path = Path(prepared.proposals[0].intended_path)
        if mutation == "deleted":
            path.write_bytes(b"# Project memory\n")
        elif mutation == "edited":
            path.write_bytes(path.read_bytes() + b"\nHuman change.\n")
        before = path.read_bytes()
        saved = await save_lessons(
            baseline, prepared, results, lambda: mutation != "disabled"
        )
        assert saved.proposals[0].disposition == "unsaved"
        assert path.read_bytes() == before
        assert "Use two checks." not in path.read_text()

    asyncio.run(scenario())


def bullet_update(target, markdown):
    from crewplane.core.memory.learning import Proposal

    return Proposal(
        proposal_id=target.identity,
        title="Replacement receipt title",
        markdown=markdown,
        qualifications=(),
        evidence=(),
        intended_path="rules.md",
        operation="update",
        target=SectionRevision.capture(target),
    )


@pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"])
@pytest.mark.parametrize("prefix", ["# Project memory\n\n", "\ufeff"])
def test_bullet_replacement_keeps_other_bytes_and_line_endings(ending, prefix):
    body = "- Check twice.\n  On staging only.\n\n- Keep this.\n"
    original = (prefix + body).replace("\n", ending).encode()
    before = section_markdown("rules.md", original)
    update = bullet_update(before[0], "- Check three times.\n  On staging only.")
    result, _ = replace_sections("rules.md", original, before, {0: update})
    assert result == original.replace(b"Check twice.", b"Check three times.")


def test_adjacent_bullet_replacements_keep_local_endings_and_unterminated_eof():
    original = b"- Check once.\r\n- Save logs.\n  Keep for a week."
    before = section_markdown("rules.md", original)
    changes = {
        0: bullet_update(before[0], "- Check twice.\n  On staging only."),
        1: bullet_update(before[1], "- Archive logs."),
    }

    result, after = replace_sections("rules.md", original, before, changes)

    assert result == b"- Check twice.\r\n  On staging only.\r\n- Archive logs."
    assert after == section_markdown("rules.md", result)


def test_bullet_replacement_rejects_overlapping_baseline_spans():
    original = b"- Check once.\n"
    (target,) = section_markdown("rules.md", original)
    changes = {
        0: bullet_update(target, "- Check twice."),
        1: bullet_update(target, "- Check once."),
    }

    with pytest.raises(
        ValueError, match="The exact replacement spans must be disjoint"
    ):
        replace_sections("rules.md", original, (target, target), changes)


@pytest.mark.parametrize(
    ("original", "error"),
    [
        (b"- Edited.\n", "The exact replacement spans must be disjoint."),
        (b"- Check once.\n", "Replacement would change section boundaries."),
    ],
)
def test_bullet_replacement_checks_baseline_before_reparsing(original, error):
    before = section_markdown("rules.md", b"- Check once.\n")
    update = bullet_update(before[0], "- Check twice.\n- Save logs.")

    with pytest.raises(ValueError) as caught:
        replace_sections("rules.md", original, before, {0: update})

    assert str(caught.value) == error


@pytest.mark.parametrize(
    "authored",
    [
        "- Verify database and cache backups.",
        "* Verify database and cache backups.",
        "+ Verify database and cache backups.",
        "1. Verify database and cache backups.",
        "- Verify **database** and cache backups.",
    ],
)
def test_replacement_cannot_claim_an_identical_human_bullet(tmp_path, authored):
    async def scenario():
        _, initial = await save_initial(tmp_path)
        path = Path(initial.proposals[0].intended_path)
        advice = "Verify database and cache backups."
        before = path.read_bytes() + f"\n{authored}\n".encode()
        path.write_bytes(before)
        baseline = capture_snapshot(tmp_path)
        results, _, pending = retained_run(tmp_path, baseline, "same-as-manual")
        updated = replacement(baseline, pending, markdown=f"- {advice}")

        prepared = prepare_publication(baseline, updated).outcome
        saved = await save_lessons(baseline, prepared, results)

        (proposal,) = saved.proposals
        assert proposal.disposition == "unsaved"
        assert proposal.markdown == f"- {advice}"
        assert not saved.writes
        assert path.read_bytes() == before

    asyncio.run(scenario())


def test_replacement_digest_tracks_only_the_replaced_rule_not_a_qualified_peer(
    tmp_path,
):
    from crewplane.core.memory.models import digest_payload

    async def scenario():
        await save_initial(tmp_path)
        revised = "- Use two checks. Keep the fallback on older releases."
        path = tmp_path / ".crewplane/memory/MEMORY.md"
        path.write_bytes(
            path.read_bytes() + f"\n{revised}\n  For staging only.\n".encode()
        )
        baseline = capture_snapshot(tmp_path)
        results, _, pending = retained_run(tmp_path, baseline, "scoped-update")
        pending = replacement(baseline, pending, markdown=revised)

        prepared = prepare_publication(baseline, pending).outcome
        outcome = await save_lessons(baseline, prepared, results)

        (proposal,) = outcome.proposals
        assert proposal.disposition == "saved"
        sections = [
            s
            for s in section_markdown(path.name, path.read_bytes())
            if s.markdown.startswith(revised)
        ]
        assert [s.markdown for s in sections] == [
            revised,
            revised + "\n  For staging only.",
        ]
        (operation,) = read_journal(results).operations
        assert operation.section_digests[proposal.proposal_id] == digest_payload(
            sections[0].content
        )

    asyncio.run(scenario())


@pytest.mark.race
@pytest.mark.parametrize("edit", ["different", "matching", "unreadable"])
def test_snapshot_guard_rejects_write_without_claiming_concurrent_bytes(
    tmp_path, monkeypatch, edit
):

    async def scenario():
        await save_initial(tmp_path)
        baseline = capture_snapshot(tmp_path)
        results, _, pending = retained_run(tmp_path, baseline, "guard-rejected")
        prepared = prepare_publication(baseline, replacement(baseline, pending))
        path = Path(prepared.outcome.proposals[0].intended_path)
        other_writer = {
            "matching": prepared.payloads[path.name],
            "different": baseline.root_file.data + b"\n- Editor text.\n",
            "unreadable": b"\xff",
        }[edit]
        write = publication_io.guarded_write_bytes

        def edit_before_guard(directory_fd, name, data, replace, guard):
            path.write_bytes(other_writer)
            write(directory_fd, name, data, replace, guard)

        monkeypatch.setattr(publication_io, "guarded_write_bytes", edit_before_guard)
        outcome = await save_lessons(baseline, prepared.outcome, results)

        (proposal,) = outcome.proposals
        assert (proposal.disposition, proposal.reason) == ("unsaved", "source_changed")
        assert proposal.actual_paths == ()
        assert path.read_bytes() == other_writer
        assert not any(op.observed for op in read_journal(results).operations)

    asyncio.run(scenario())


@pytest.mark.race
def test_missing_nested_destination_is_rejected_before_publication(tmp_path):
    import hashlib

    from crewplane.artifacts.memory.publication_io import publish_operation, writer_lock
    from crewplane.artifacts.memory.publication_journal import Operation
    from crewplane.artifacts.memory.snapshot import SourceChanged

    root = initialize_memory(tmp_path).parent
    target = root / "topics/release.md"
    target.parent.mkdir()
    before = b"- Run one check.\n"
    after = b"- Run two checks.\n"
    target.write_bytes(before)
    baseline = capture_snapshot(tmp_path)
    operation = Operation(
        path="topics/release.md",
        before=hashlib.sha256(before).hexdigest(),
        after=hashlib.sha256(after).hexdigest(),
        proposals=("update",),
        stage="update",
    )

    async def scenario():
        async with writer_lock(baseline) as fd:
            relocated = target.parent.with_name("relocated")
            target.parent.rename(relocated)
            with pytest.raises(SourceChanged):
                publish_operation(fd, baseline, operation, after)
            assert (relocated / target.name).read_bytes() == before

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("boundary", "error_code", "expected_reason"),
    [
        ("before", errno.EIO, "original_fingerprint_confirmed"),
        ("before", errno.EACCES, "permission_denied"),
        ("before", errno.ENOSPC, "storage_full"),
        ("after", errno.EIO, "observed_locations"),
        ("after", errno.EACCES, "observed_locations"),
        ("journal", errno.EIO, "readback_confirmed_journal_update_failed"),
    ],
)
def test_update_interruption_reports_observed_bytes_without_downgrading_save(
    tmp_path, monkeypatch, boundary, error_code, expected_reason
):
    from crewplane.artifacts.memory import writer

    async def scenario():
        await save_initial(tmp_path)
        baseline = capture_snapshot(tmp_path)
        results, stages, pending = retained_run(tmp_path, baseline, "interrupted")
        prepared = prepare_delivery(
            stages,
            results,
            prepare_publication(baseline, replacement(baseline, pending)).outcome,
            Console(file=io.StringIO()),
        )
        publish, journal = writer.publish_operation, writer.write_journal

        def interrupt_publish(*args):
            if boundary == "before":
                raise OSError(error_code, "before publication")
            publish(*args)
            if boundary == "after":
                raise OSError(error_code, "after publication before observation")

        def interrupt_journal(directory, value):
            if boundary == "journal" and any(op.observed for op in value.operations):
                raise OSError(error_code, "observation receipt unavailable")
            journal(directory, value)

        monkeypatch.setattr(writer, "publish_operation", interrupt_publish)
        monkeypatch.setattr(writer, "write_journal", interrupt_journal)
        outcome = await writer.save_lessons(baseline, prepared, results)
        assert outcome.counts()["updated_count"] == int(boundary != "before")
        assert outcome.counts()["added_count"] == 0
        proposal = outcome.proposals[0]
        assert proposal.disposition == ("unsaved" if boundary == "before" else "saved")
        assert proposal.reason == expected_reason
        if boundary == "journal":
            assert outcome.permission_issue is None
        else:
            assert outcome.permission_issue == "interrupted"
            assert "Automatic editing" in render_learning(outcome)
        actual = Path(proposal.intended_path).read_bytes()
        assert (b"Use two checks." in actual) == (boundary != "before")
        if boundary == "before":
            assert actual == baseline.root_file.data
        else:
            assert proposal.last_confirmed_paths == (proposal.intended_path,)

        console = Console(file=io.StringIO())
        finalize_delivery(stages, results, outcome, console)
        if boundary != "journal":
            assert read_outcome(results).permission_issue == "interrupted"
            assert "Automatic editing" in console.file.getvalue()
            assert "Automatic editing" in Path(outcome.summary_path).read_text()
        path = Path(proposal.intended_path)
        path.write_bytes(baseline.root_file.data)
        owners = current_permissions(capture_snapshot(tmp_path))
        assert proposal.target.section_id not in owners
        if boundary != "before":
            path.write_bytes(actual)
            (results / RECEIPT).unlink()
            path.write_bytes(baseline.root_file.data)
            assert proposal.target.section_id not in current_permissions(
                capture_snapshot(tmp_path)
            )
            monkeypatch.setattr(writer, "publish_operation", publish)
            monkeypatch.setattr(writer, "write_journal", journal)
            later, _ = await save_initial(tmp_path, "- Check replicas.", key="later")
            current = capture_snapshot(tmp_path)
            assert set(current_permissions(current)) == {
                current.lesson_matcher.sections[-1].identity
            }
            results.rename(tmp_path / "archived-update")
            assert proposal.target.section_id not in current_permissions(
                capture_snapshot(tmp_path)
            )

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "copy",
    [
        b"* Run one check.\n",
        b"* Run one\n  check.\n",
        b"- Run **one** check.\n",
        f"- Run one check. {PARTIAL_VERIFICATION}\n".encode(),
    ],
)
def test_replacement_leaves_both_formatted_copies_in_one_file(tmp_path, copy):
    _, initial = asyncio.run(save_initial(tmp_path, "- Run one check."))
    root = Path(initial.proposals[0].intended_path)
    before = root.read_bytes() + copy
    root.write_bytes(before)
    baseline = capture_snapshot(tmp_path)
    results, _, outcome = retained_run(tmp_path, baseline, "replace")
    pending = replacement(baseline, outcome, target_body="Run one check.")

    prepared = prepare_publication(baseline, pending).outcome
    saved = asyncio.run(save_lessons(baseline, prepared, results))

    (proposal,) = saved.proposals
    assert proposal.disposition == "unsaved"
    assert proposal.reason == "multiple_live_copies"
    assert root.read_bytes() == before
    report = render_learning(saved)
    assert f"{root} (line {proposal.target.line})" in report
    assert f"{root} (line {proposal.target.line + 1})" in report


WRAPPED_VERIFICATION = PARTIAL_VERIFICATION.replace(" invocation", "\n  invocation")


@pytest.mark.parametrize(
    "original,copy,blocked",
    [
        *(
            (
                memory_bullet(advice).removeprefix("- "),
                memory_bullet(qualified),
                same_rule,
            )
            for advice, qualified, same_rule in REMINDER_CASES
        ),
        *(
            ("Run one check.", prefix + "Run one check.", True)
            for prefix, _ in LIST_ITEM_PREFIXES
        ),
        ("Run one check.", "1.\n   Run two checks.", False),
        ("Run one check.", "1.\n   Run one check. Only in staging.", False),
        (f"Run one check.\n  {PARTIAL_VERIFICATION}", "- Run one check.", True),
        ("Run one check.", f"- Run one check.\n  {PARTIAL_VERIFICATION}", True),
        ("Run one check.", f"- Run one check.\n  {WRAPPED_VERIFICATION}", True),
        ("Run one check.", f"- Run one check. {WRAPPED_VERIFICATION}", True),
        ("Run one check.", f"- Run one check.  \n  {WRAPPED_VERIFICATION}", True),
        (
            "Release steps:\n  1. Test.",
            f"- Release steps:\n  1. Test.\n\n  {WRAPPED_VERIFICATION}",
            True,
        ),
        (f"Run one check. {PARTIAL_VERIFICATION}", "- Run one check.", True),
        ("Run one check.", f"- Run one check. `{PARTIAL_VERIFICATION}`", False),
        (
            "Run one [check](guide.md).",
            f"* Run **one** [check](../guide.md). {WRAPPED_VERIFICATION}",
            True,
        ),
        (
            "Release steps:\n  1. Test.\n  2. Publish.",
            "- Release steps:\n    1. Test.\n    2. Publish.",
            True,
        ),
        (
            "Run one check.",
            "- Run one check.\n  " + WRAPPED_VERIFICATION.replace("\n", "  \n"),
            True,
        ),
        (
            "Run `verify`. Only on staging.",
            "- Run `verify`. "
            + "  \n  ".join(PARTIAL_VERIFICATION.split())
            + " Only on staging.",
            True,
        ),
        (
            "Run `verify`.",
            "- Run `verify`. "
            + WRAPPED_VERIFICATION.replace("\n", "  \n")
            + " Only on staging.",
            False,
        ),
        (
            "Run one check.",
            f"- Run one check.\n  {WRAPPED_VERIFICATION}\n  Only on staging.",
            False,
        ),
        (
            "Run one [check](guide.md).",
            f"- Run one [check][g].\n  {WRAPPED_VERIFICATION}\n\n  [g]: ../guide.md",
            True,
        ),
        (
            f"Run one check.\n  {PARTIAL_VERIFICATION}",
            f"- Run one check. {PARTIAL_VERIFICATION}",
            True,
        ),
        (
            f"Run one [check][g].\n  {PARTIAL_VERIFICATION}\n\n  [g]: guide.md",
            "- Run one [check](../guide.md).",
            True,
        ),
        (
            "Run one check.",
            f"- Run one check.\n\n  ```\n  {PARTIAL_VERIFICATION}\n  ```",
            False,
        ),
        (
            "Read [guide](https://example.org/guide).",
            "- Read [guide](https://example.org/ops/../guide).",
            True,
        ),
        ("Read [guide](/guide).", "- Read [guide](/ops/../guide).", True),
        (
            "Read [guide](https://example.org).",
            "- Read [guide](https://EXAMPLE.org:443/).",
            True,
        ),
        (
            "Run:\n\n  ```sh\n  verify\n  ```",
            "- Run:\n\n  ``` sh\n  verify\n  ```",
            True,
        ),
        ("Run:\n\n  ```\n  verify\n  ```", "- Run:\n\n      verify", True),
        (
            "Read [guide](//docs.example.org/policy).",
            "- Read [guide](//DOCS.example.org/policy).",
            True,
        ),
        ("Run one check.", "- Run  one check.", True),
        ("Run one check.", "- Run one&nbsp;check.", True),
        ("Run one check.", "- Run one check.&nbsp;", True),
        ("Run one check.", "- &#160;Run **one** check.&#xA0;", True),
        ("Run one check.", "- Run one check.\u00a0", True),
        ("Run `one`", "- Run `one`&nbsp;", True),
        ("Run `one`", "- Run `one\u00a0`", False),
        ("Run one check.", "- Run one\u00a0check.", True),
        ("Run one check.", "- Run one\u202fcheck.", True),
        ("Run one check.", "- Run **one**\u2003 check.", True),
        ("Run `one check`.", "- Run `one\u00a0check`.", False),
        ("Run one check.", "- Run _one_ check.", True),
        ("Run one check.", "- Run <strong>one</strong> check.", True),
        ("Run one check.", "- Run <b>one</b> check.", True),
        ("Run one check.", "- Run <I>one</I> check.", True),
        ("Run *one* check.", "- Run <EM>one</EM> check.", True),
        ("Run one check.", '- Run <strong class="count">one</strong> check.', False),
        ("Run one check.", "- Run `<em>one</em>` check.", False),
        ("Run `one check`.", "- Run `one  check`.", False),
        ("Run one check.", "- Run `one` check.", False),
        ("Run one check.", "- Run **two** checks.", False),
        (
            "Check ![Staging and production](routing.png).",
            "- Check ![Staging and **production**](../routing.png).",
            True,
        ),
        ("Check ![staging](routing.png).", "- Check ![live](../routing.png).", False),
        ("Check ![staging](routing.png).", "- Check ![staging](routing.png).", False),
        ("Run one check.", "- Read [log](log%FF.txt).", False),
        (
            "Read [Log](../outside/log%FF.txt#line).",
            "- Read [Log](../../outside/log%FF.txt#line).",
            True,
        ),
        (
            "Read [Log](log%FF.txt#line).",
            '- Read <a href="../log%ff.txt#line">Log</a>.',
            True,
        ),
        (
            "Read [Log](../outside/log%FF.md#line).",
            "- Read [Log](../../outside/log%ff.md#line).",
            True,
        ),
        (
            "Read [Log](../out%FFside/log.md#line).",
            "- Read [Log](../../out%ffside/log.md#line).",
            True,
        ),
        (
            "Read [Log](../outside/log%FF.txt#line).",
            "- Read [Log](../../outside/log%FE.txt#line).",
            False,
        ),
        ("Read [policy](policy.md).", '- Read [policy](../policy.md "Draft").', False),
        ("Read [policy](policy.md).", "- [g]: ../policy.md\n  Read [policy][g].", True),
        ("Read [policy](policy.md).", "- [g]: policy.md\n  Read [policy][g].", False),
        (
            "Read [policy](policy.md).",
            "[g]: ../policy.md\n\n- Read [policy][g].\n\n  [g]: other.md",
            True,
        ),
        (
            'Read <a href="policy.md">policy</a>.',
            '- Read <a href="../policy.md">policy</a>.',
            True,
        ),
        (
            'Read <a href="policy.md">policy</a>.',
            '- Read <a href="policy.md">policy</a>.',
            False,
        ),
        (
            'Read <a href="policy.md">policy</a>.',
            '- Read <a href="..\n  /policy.md">policy</a>.',
            True,
        ),
        ("Run one check.", "- See <style>p { color: red }</style> docs.", False),
        (
            "Read [policy](policy.md).",
            "- Read [policy][guide].\n\n[guide]: ../policy.md",
            True,
        ),
        (
            "Read [policy](policy.md).",
            "- Read [policy][guide].\n\n[guide]: policy.md",
            False,
        ),
        (
            "Read [policy](policy.md).",
            "- Read [policy][guide].\n\n\t[guide]: ../policy.md",
            True,
        ),
        (
            "Read [policy](policy.md).",
            "- Read [policy][guide].\n\n\t[guide]: policy.md",
            False,
        ),
        (
            "Release steps:\n  1. Test.\n  2. Publish.",
            "- Release steps:\n  1. Test.\n  1. Publish.",
            True,
        ),
        (
            "Release steps:\n\n  1. Test.\n  2. Publish.",
            "- Release steps:\n\n  3. Test.\n  4. Publish.",
            False,
        ),
        ("Run one check.", "- Run one\n  check.", True),
        ("Run one check.  \n  Stop.", "* Run one\n  check.  \n  Stop.", True),
        ("Run one check.", "- Run one  \n  check.", False),
        ("Run one check.", "- Run one\n\n  check.", False),
        ("Mark [approved] after review.", "- Mark [approved] after review.", True),
        ("Mark [approved] after review.", "* Mark [approved] after review.", True),
        (
            "Mark [approved]. Read [policy](policy.md).",
            "- Mark [approved]. Read [policy](policy.md).",
            False,
        ),
        ("Read [policy](policy.md).", "- Read [policy](../policy.md).", True),
        (
            "Read [policy](../memory/checks.md#rollback).",
            "- Read [policy](../checks.md#rollback).",
            True,
        ),
        (
            "Read [policy](checks.md#rollback).",
            "- Read [policy](../../memory/checks.md#rollback).",
            True,
        ),
        *(
            pytest.param(
                "Read [policy](checks.md#rollback).",
                "- Read [policy](../../memory/CHECKS.md#rollback).",
                alias,
                id="topic-alias" if alias else "distinct-topics",
            )
            for alias in (True, False)
        ),
        *(
            pytest.param(
                "Read [policy](caf%C3%A9.md#rollback).",
                "- Read [policy](../cafe%CC%81.md#rollback).",
                alias,
                id="unicode-alias" if alias else "distinct-unicode-topics",
            )
            for alias in (True, False)
        ),
        (
            "Read [policy](checks.md#rollback).",
            "- Read [policy](../../MEMORY/CHECKS.md#rollback).",
            True,
        ),
        (
            "Read [policy](checks.md#ops+checks).",
            "- Read [policy](../checks.md#ops%2Bchecks).",
            True,
        ),
        (
            "Read [policy](checks.md#rollback).",
            "- Read [policy](../../outside/checks.md#rollback).",
            False,
        ),
        (
            "Read [policy](release-notes.md#checks).",
            "- Read [policy](../release%2Dnotes.md#checks).",
            True,
        ),
        ("Read [policy](café.md).", "- Read [policy](../caf%c3%a9.md).", True),
        (
            "Read [policy](policy.md?view=one#café).",
            "- Read [policy](../policy.md?view=one#caf%c3%a9).",
            True,
        ),
        (
            "Read [policy](policy.md#café).",
            "- Read [policy](../policy.md#Caf%c3%a9).",
            False,
        ),
        (
            "Read [policy](policy.md?branch=release%2F2).",
            "- Read [policy](../policy.md?branch=release%2f2).",
            True,
        ),
        (
            "Read [policy](/policy.md?branch=release%2F2).",
            "- Read [policy](/policy.md?branch=release%2f2).",
            True,
        ),
        (
            "Read [policy](policy.md?branch=release%2F2).",
            "- Read [policy](../policy.md?branch=release/2).",
            False,
        ),
        ("Read [policy](a/b.md).", "- Read [policy](../a%2Fb.md).", False),
        (
            "Read [policy](https://example.org/a%20b?x=1&y=2).",
            '- Read <a href="https://example.org/a b?x=1&amp;y=2">policy</a>.',
            True,
        ),
        (
            "Read [policy](policy.md).",
            '- Read <a href="../policy.md">policy</a>.',
            True,
        ),
        ("Read [policy](policy.md).", '- Read <a href="policy.md">policy</a>.', False),
        (
            "Read [policy](https://docs.example.org/a%2Fb).",
            "- Read [policy](https://docs.example.org/a%2fb).",
            True,
        ),
        (
            "Read [policy](https://docs.example.org/a%2Fb).",
            "- Read [policy](https://docs.example.org/a/b).",
            False,
        ),
        ("Read [policy](policy.md).", "- Read\n  [policy](../policy.md).", True),
        ("Read [policy](policy.md).", "- Read\n  [policy](policy.md).", False),
        ("Read [policy](policy.md).", "- Read [policy](policy.md).", False),
    ],
)
def test_replacement_requires_one_live_copy_across_files(
    tmp_path, monkeypatch, original, copy, blocked
):
    memory = initialize_memory(tmp_path).parent
    if "checks.md#rollback" in original:
        (memory / "checks.md").write_bytes(b"# Rollback\n")
    if "release-notes.md#checks" in original:
        (memory / "release-notes.md").write_bytes(b"# Checks\n")
    if "#café" in original:
        (memory / "policy.md").write_bytes("# Café\n".encode())
    if "/MEMORY/" in copy:
        write_memory_directory_variant(memory, monkeypatch, True)
    if "ops%2B" in copy:
        (memory / "checks.md").write_bytes(b'<span id="ops+checks">Checks</span>\n')
    if "CHECKS.md" in copy:
        write_topic_case_variants(memory / "checks.md", monkeypatch, blocked)
    if "cafe%CC%81.md" in copy:
        write_topic_variants(
            memory / "café.md", memory / "cafe\u0301.md", monkeypatch, blocked
        )
    _, initial = asyncio.run(save_initial(tmp_path, f"- {original}"))
    root = Path(initial.proposals[0].intended_path)
    before = root.read_bytes()
    other = root.parent / "topics/checks.md"
    other.parent.mkdir()
    other.write_bytes(f"{copy}\n".encode())
    baseline = capture_snapshot(tmp_path)
    results, _, outcome = retained_run(tmp_path, baseline, "replace")
    pending = replacement(baseline, outcome, target_body=original)
    assert pending.proposals[0].permission_id is not None

    prepared = prepare_publication(baseline, pending).outcome
    saved = asyncio.run(save_lessons(baseline, prepared, results))

    (proposal,) = saved.proposals
    assert other.read_bytes() == f"{copy}\n".encode()
    if blocked:
        assert proposal.disposition == "unsaved"
        assert root.read_bytes() == before
        report = render_learning(saved)
        assert f"{root} (line {proposal.target.line})" in report
        (peer,) = baseline.sections_by_path["topics/checks.md"]
        assert f"{other} (line {peer.line})" in report
        assert proposal.markdown in report
    else:
        assert proposal.disposition == "saved"
        assert proposal.markdown.encode() in root.read_bytes()


@pytest.mark.parametrize("selected", [0, 1])
def test_indistinguishable_current_sections_never_grant_update_ownership(
    tmp_path, selected
):
    async def scenario():
        _, initial = await save_initial(tmp_path)
        path = Path(initial.proposals[0].intended_path)
        baseline = capture_snapshot(tmp_path)
        results, _, outcome = retained_run(tmp_path, baseline, "next")
        authorized = replacement(baseline, outcome)
        original = next(
            s
            for s in section_markdown(baseline.root_path, baseline.root_file.data)
            if "lesson about initial." in s.markdown
        )
        path.write_bytes(path.read_bytes() + b"\n" + original.markdown.encode() + b"\n")
        duplicated = capture_snapshot(tmp_path)
        copies = tuple(
            s
            for s in section_markdown(duplicated.root_path, duplicated.root_file.data)
            if s.markdown == original.markdown
        )
        assert len(copies) == 2
        targets = tuple(SectionRevision.capture(s) for s in copies)
        assert (
            current_permissions(duplicated)
            .keys()
            .isdisjoint(t.section_id for t in targets)
        )
        proposal = authorized.proposals[0].model_copy(
            update={
                "target": targets[selected],
                "comparison": authorized.proposals[0].comparison.model_copy(
                    update={"section_ids": (targets[selected].section_id,)}
                ),
            }
        )
        # Retained proof from before the copy is insufficient at publication too.
        prepared = prepare_publication(
            duplicated, authorized.model_copy(update={"proposals": (proposal,)})
        ).outcome
        before = path.read_bytes()
        saved = await save_lessons(duplicated, prepared, results)
        assert saved.proposals[0].disposition == "unsaved"
        assert saved.proposals[0].reason == "replacement_proof_or_scope_changed"
        assert path.read_bytes() == before

    asyncio.run(scenario())


@pytest.mark.parametrize("with_addition", [False, True])
def test_normalized_noop_update_finalizes_as_already_present(tmp_path, with_addition):
    from crewplane.core.memory.candidates import LessonProposal
    from crewplane.core.memory.packets import PacketContents
    from crewplane.core.memory.proposal_batch_classifier import classify_candidates
    from tests.helpers.memory import lesson_document

    async def scenario():
        body = "Keep this complete lesson."
        markdown = f"- {body}"
        _, initial = await save_initial(tmp_path, markdown)
        baseline = capture_snapshot(tmp_path)
        results, stages, outcome = retained_run(tmp_path, baseline, "same")
        target = next(
            section
            for section in section_markdown(baseline.root_path, baseline.root_file.data)
            if section.markdown == markdown
        )
        item = authority(tmp_path, replacement_decision(markdown, markdown)).model_copy(
            update={"run_id": outcome.identity.run_id}
        )
        packet = PacketContents(
            parent_run_id=outcome.identity.run_id,
            parent_run_key=outcome.identity.artifact_key,
            workflow_signature=outcome.identity.workflow_signature,
            parent_outcome="succeeded",
            qualifications=(),
            evidence=(item,),
            captured_at=item.captured_at,
            nodes=(),
        ).seal()
        candidate = LessonProposal(
            title="A proposed new title",
            body=body,
            evidence_ids=(item.evidence_id,),
            comparison=LessonComparison(
                decision="replace",
                section_ids=(target.identity,),
                authority_evidence_id=item.evidence_id,
                authority_quote=item.excerpt,
            ),
        )
        classified = classify_candidates(
            lesson_document(candidate),
            packet,
            (target,),
            Path(initial.proposals[0].intended_path),
            outcome.identity,
            supplied_section_ids=frozenset({target.identity}),
        )
        assert classified[0].markdown == target.markdown
        before = Path(initial.proposals[0].intended_path).read_bytes()
        if with_addition:
            addition = outcome.proposals[0].model_copy(
                update={
                    "proposal_id": "e" * 64,
                    "markdown": "- Keep this different rule.",
                }
            )
            classified = (*classified, addition)
        authorized = bind_permissions(
            baseline, outcome.model_copy(update={"proposals": classified})
        )
        prepared = prepare_publication(baseline, authorized).outcome
        assert bool(prepared.writes) == with_addition
        assert prepared.proposals[0].disposition == "duplicate"
        assert prepared.proposals[0].actual_paths == (classified[0].intended_path,)
        if with_addition:
            assert prepared.writes[0].proposal_ids == (addition.proposal_id,)
        console = Console(file=io.StringIO())
        pending = prepare_delivery(stages, results, prepared, console)
        saved = await save_lessons(baseline, pending, results)
        final = finalize_delivery(stages, results, saved, console)
        assert read_outcome(results) == final
        assert final.counts()["duplicate_count"] == 1
        assert final.counts()["updated_count"] == 0
        assert final.counts()["added_count"] == int(with_addition)
        if not with_addition:
            assert "already exists" in console.file.getvalue()
            assert Path(classified[0].intended_path).read_bytes() == before

    asyncio.run(scenario())

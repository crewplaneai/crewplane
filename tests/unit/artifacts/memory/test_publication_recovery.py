import asyncio
import hashlib
from unittest.mock import Mock

import pytest

from crewplane.artifacts.memory import publication_recovery, writer
from crewplane.artifacts.memory.publication_journal import (
    Operation,
    WriteJournal,
    read_journal,
)
from crewplane.artifacts.memory.publication_recovery import (
    finish_pending,
    reconcile_append,
)
from crewplane.artifacts.memory.snapshot import capture_snapshot
from crewplane.cli.memory.setup_project import initialize_directory
from tests.helpers.memory import learning_outcome
from tests.helpers.platforms import requires_project_memory

pytestmark = requires_project_memory


@pytest.mark.parametrize("matching", [False, True])
def test_finish_pending_distinguishes_empty_selection_and_refreshes_duplicates(
    tmp_path, matching
):
    initialize_directory(tmp_path)
    snapshot = capture_snapshot(tmp_path)
    outcome = learning_outcome(snapshot, tmp_path, "Original")
    (pending,) = outcome.proposals
    duplicate = (
        learning_outcome(snapshot, tmp_path, "Duplicate")
        .proposals[0]
        .model_copy(
            update={
                "disposition": "duplicate",
                "duplicate_of": pending.proposal_id,
                "markdown": pending.markdown if matching else "- Different advice.",
                "actual_paths": (pending.intended_path,),
            }
        )
    )
    outcome = outcome.model_copy(update={"proposals": (pending, duplicate)})

    unchanged, cleared = finish_pending(outcome, "saved", "confirmed", set()).proposals
    saved, inherited = finish_pending(outcome, "saved", "confirmed").proposals

    assert unchanged == pending
    assert cleared == duplicate.model_copy(update={"actual_paths": ()})
    assert saved.disposition == "saved"
    assert saved.reason == "confirmed"
    assert saved.actual_paths == (pending.intended_path,)
    assert inherited.actual_paths == (saved.actual_paths if matching else ())
    assert outcome.proposals == (pending, duplicate)


def test_reconcile_applies_rejections_in_order_before_validating_append(
    tmp_path, monkeypatch
):
    root = initialize_directory(tmp_path)
    snapshot = capture_snapshot(tmp_path)
    outcome = learning_outcome(snapshot, tmp_path, "Unsafe")
    unsafe, accepted, retained = (
        learning_outcome(snapshot, tmp_path, title).proposals[0]
        for title in ("Unsafe", "Accepted", "Retained")
    )
    outcome = outcome.model_copy(update={"proposals": (unsafe, accepted, retained)})
    append = Operation(
        path=root.name,
        before=snapshot.root_file.sha256,
        after="a" * 64,
        proposals=(accepted.proposal_id, retained.proposal_id),
        stage="append",
    )
    journal = WriteJournal(
        identity=outcome.identity,
        baseline_id=snapshot.snapshot_id,
        checkout=snapshot.checkout,
        directory=snapshot.directory,
        operations=(append,),
        incomplete_proposals=(unsafe.proposal_id,),
    )
    recovered = reconcile_append(outcome, tmp_path, journal, snapshot)
    assert [proposal.reason for proposal in recovered.proposals] == [
        "unsafe_markdown_append",
        "original_fingerprint_confirmed",
        "original_fingerprint_confirmed",
    ]

    monkeypatch.setattr(
        publication_recovery,
        "publication_sources",
        Mock(
            side_effect=AssertionError("Invalid journal acquired publication sources.")
        ),
    )
    reordered_append = append.model_copy(update={"proposals": append.proposals[::-1]})
    reordered = journal.model_copy(update={"operations": (reordered_append,)})
    both_rejected = reordered.model_copy(
        update={"capacity_proposals": (unsafe.proposal_id,)}
    )
    wrong_identity = both_rejected.model_copy(update={"baseline_id": "b" * 64})

    for invalid, message in (
        (wrong_identity, "identity does not match the original learning attempt"),
        (both_rejected, "does not match the rejected proposals"),
        (reordered, "does not match the original proposals"),
    ):
        with pytest.raises(ValueError, match=message):
            reconcile_append(outcome, tmp_path, invalid)


@pytest.mark.parametrize("observed", [False, True])
def test_changed_append_content_requires_a_save_observation(tmp_path, observed):
    root = initialize_directory(tmp_path)
    snapshot = capture_snapshot(tmp_path)
    outcome = learning_outcome(snapshot, tmp_path)
    (proposal,) = outcome.proposals
    journal = WriteJournal(
        identity=outcome.identity,
        baseline_id=snapshot.snapshot_id,
        checkout=snapshot.checkout,
        directory=snapshot.directory,
        operations=(
            Operation(
                path=root.name,
                before=snapshot.root_file.sha256,
                after="a" * 64,
                proposals=(proposal.proposal_id,),
                stage="append",
                observed=observed,
            ),
        ),
    )
    changed = (proposal.markdown + "\n\n## Later edit\n\nKeep this change.\n").encode()
    root.write_bytes(changed)

    (recovered,) = reconcile_append(outcome, tmp_path, journal).proposals

    assert recovered.disposition == ("saved" if observed else "save_unconfirmed")
    assert recovered.reason == (
        "observed_locations" if observed else "inspect_before_copying"
    )
    assert recovered.actual_paths == ((str(root),) if observed else ())
    assert root.read_bytes() == changed


def test_organization_prefers_current_root_to_renamed_append_and_keeps_copy(tmp_path):
    root = initialize_directory(tmp_path)
    snapshot = capture_snapshot(tmp_path)
    outcome = learning_outcome(snapshot, tmp_path, "Moved")
    (moved,) = outcome.proposals
    (retained,) = learning_outcome(snapshot, tmp_path, "Retained").proposals
    outcome = outcome.model_copy(update={"proposals": (moved, retained)})
    asyncio.run(writer.save_lessons(snapshot, outcome, tmp_path))
    journal = read_journal(tmp_path)
    (append,) = journal.operations
    renamed = root.rename(root.with_name("renamed.md"))
    current_root = (moved.markdown + "\n").encode()
    root.write_bytes(current_root)
    copied = root.with_name("topic.md")
    copy_bytes = ("# Topic\n\n" + moved.markdown + "\n").encode()
    copied.write_bytes(copy_bytes)
    move = (
        Operation(
            path=copied.name,
            before=None,
            after=hashlib.sha256(copy_bytes).hexdigest(),
            proposals=(moved.proposal_id,),
            stage="copy",
        ),
        Operation(
            path=root.name,
            before=append.after,
            after=hashlib.sha256(retained.markdown.encode()).hexdigest(),
            proposals=(moved.proposal_id,),
            stage="remove",
        ),
    )

    recovered = reconcile_append(
        outcome, tmp_path, journal.model_copy(update={"operations": (append, *move)})
    )

    assert recovered.organization_status == "unconfirmed"
    assert tuple(proposal.actual_paths for proposal in recovered.proposals) == (
        (str(root), str(copied)),
        (str(renamed),),
    )
    assert root.read_bytes() == current_root
    assert copied.read_bytes() == copy_bytes

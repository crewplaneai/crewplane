import json

import pytest

from crewplane.core.memory.learning import (
    LearningIdentity,
    LearningOutcome,
    Proposal,
)
from crewplane.core.memory.lesson_comparison import LessonComparison
from crewplane.core.memory.packets import PacketContents
from crewplane.core.memory.proposal_batch_classifier import classify_candidates
from crewplane.core.memory.sections import section_markdown
from tests.helpers.memory import compatible_lesson, evidence_receipt, lesson_document


@pytest.fixture
def identity():
    return LearningIdentity(
        run_id="run",
        artifact_key="key",
        workflow_signature="a" * 64,
        attempt_id="b" * 32,
    )


@pytest.fixture
def packet(identity):
    evidence = evidence_receipt(run_id=identity.run_id)
    return PacketContents(
        parent_run_id=identity.run_id,
        parent_run_key=identity.artifact_key,
        workflow_signature=identity.workflow_signature,
        parent_outcome="succeeded",
        qualifications=("Review required.",),
        evidence=(evidence,),
        captured_at=evidence.captured_at,
        nodes=(),
    ).seal()


@pytest.mark.parametrize("revision", [0, 3])
@pytest.mark.parametrize("retirement_failed", [False, True])
def test_receipt_json_omits_unset_revision_and_absent_duplicate_evidence(
    identity, revision, retirement_failed
):
    saved = Proposal(
        proposal_id="1" * 64,
        title="Verify",
        markdown="- Verify the lease.",
        qualifications=(),
        evidence=(),
        intended_path="MEMORY.md",
        disposition="saved",
        reason="current_location_unconfirmed",
        verification_group_id="4" * 64,
    )
    linked = saved.model_copy(
        update={
            "proposal_id": "2" * 64,
            "disposition": "duplicate",
            "reason": "duplicate_proposal",
            "duplicate_of": saved.proposal_id,
        }
    )
    uncertain = saved.model_copy(
        update={
            "proposal_id": "3" * 64,
            "disposition": "save_unconfirmed",
            "verification_group_id": None,
            "reason": "",
        }
    )
    outcome = LearningOutcome(
        identity=identity,
        summary_path="summary.md",
        receipt_path="memory-learning.json",
        extraction_status="succeeded",
        extraction_reason_code="completed",
        extraction_reason="Extraction completed",
        proposals=(saved, linked, uncertain),
        prepared_copies=("terminal",),
        delivery_revision=revision,
        permission_retirement_failed=retirement_failed,
    )
    expected = outcome.model_dump(mode="json")
    del expected["interrupted_replacements"]
    if not retirement_failed:
        del expected["permission_retirement_failed"]
    if not revision:
        del expected["delivery_revision"]
    del expected["proposals"][0]["duplicate_of"]
    del expected["proposals"][2]["duplicate_of"]
    del expected["proposals"][2]["verification_group_id"]
    for proposal in expected["proposals"]:
        del proposal["equivalent_section_digest"]
    expected.update(
        validated_extracted_count=3,
        new_proposal_count=2,
        duplicate_count=1,
        saved_count=1,
        added_count=1,
        updated_count=0,
        unsaved_count=0,
        unconfirmed_count=1,
        manual_action_count=1,
        new_review_items_emitted=2,
        save_status="unconfirmed",
    )

    assert json.dumps(outcome.payload()) == json.dumps(expected)


def test_citations_are_validated_before_classifying_the_batch(
    packet, identity, tmp_path
):
    oversized = compatible_lesson(
        title="Verify",
        body="é" * 18_000,
        evidence_ids=(packet.evidence[0].evidence_id,),
    )
    missing = compatible_lesson(
        title="Second", body="Verify", evidence_ids=("unknown",)
    )

    with pytest.raises(ValueError, match="Complete extracted lesson exceeds"):
        classify_candidates(
            lesson_document(oversized), packet, (), tmp_path / "MEMORY.md", identity
        )
    with pytest.raises(ValueError, match="Unknown or missing evidence reference"):
        classify_candidates(
            lesson_document(oversized, missing),
            packet,
            (),
            tmp_path / "MEMORY.md",
            identity,
        )
    with pytest.raises(ValueError, match="Unknown or missing evidence reference"):
        classify_candidates(
            lesson_document(missing, oversized),
            packet,
            (),
            tmp_path / "MEMORY.md",
            identity,
        )


def test_explicit_conflict_survives_a_matching_proposal_or_existing_bullet(
    packet, identity, tmp_path
):
    candidate = compatible_lesson(
        title="Verify",
        body="Verify the lease.",
        evidence_ids=(packet.evidence[0].evidence_id,),
    )
    (current,) = section_markdown("other.md", b"- Skip lease verification.\n")
    conflict = candidate.model_copy(
        update={
            "comparison": LessonComparison(
                decision="conflict",
                section_ids=(current.identity,),
                explanation="Current guidance skips verification.",
                missing_decision="Decide whether the lease must be verified.",
            )
        }
    )
    document = lesson_document(conflict, candidate)
    target = tmp_path / "MEMORY.md"

    first, second = classify_candidates(document, packet, (current,), target, identity)
    assert (first.disposition, first.reason) == (
        "unsaved",
        "conflicting_current_memory",
    )
    assert (second.disposition, second.reason) == ("duplicate", "duplicate_proposal")
    assert second.duplicate_of == first.proposal_id
    assert first.markdown == second.markdown

    canonical = candidate.model_copy(update={"tags": ("Queue",)})
    (stored,) = classify_candidates(
        lesson_document(canonical), packet, (), target, identity
    )
    sections = section_markdown("existing.md", stored.markdown.encode())
    earlier = candidate.model_copy(update={"tags": ("Lease",)})
    prior, chosen = classify_candidates(
        lesson_document(earlier, conflict),
        packet,
        (*sections, current),
        target,
        identity,
    )
    assert (prior.disposition, prior.reason) == ("duplicate", "already_present")
    assert prior.actual_paths == (str(tmp_path / "existing.md"),)
    assert (chosen.disposition, chosen.reason) == (
        "unsaved",
        "conflicting_current_memory",
    )
    assert chosen.conflicting_sections == first.conflicting_sections
    assert not chosen.actual_paths
    assert chosen.duplicate_of is None

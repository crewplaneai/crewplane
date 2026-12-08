import json

import pytest

from crewplane.core.memory.candidates import LessonProposal
from crewplane.core.memory.learning import (
    LearningIdentity,
    LearningOutcome,
    Proposal,
    classify_candidates,
)
from crewplane.core.memory.models import digest_payload
from crewplane.core.memory.packets import EvidencePacket
from crewplane.core.memory.sections import section_markdown
from tests.helpers.memory import evidence_receipt, lesson_document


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
    semantic = {
        "parent_run_id": identity.run_id,
        "parent_run_key": identity.artifact_key,
        "workflow_signature": identity.workflow_signature,
        "parent_outcome": "succeeded",
        "qualifications": ("Review required.",),
        "evidence": [evidence.semantic_payload()],
        "omissions": (),
    }
    return EvidencePacket.model_validate(
        {
            **semantic,
            "captured_at": evidence.captured_at,
            "evidence": (evidence,),
            "packet_digest": digest_payload(semantic),
        }
    )


@pytest.mark.parametrize("revision", [0, 3])
def test_receipt_json_omits_only_unset_revision_and_unlinked_proposals(
    identity, revision
):
    saved = Proposal(
        proposal_id="1" * 64,
        title="Verify",
        markdown="## Verify\n\nVerify the lease.",
        qualifications=(),
        evidence=(),
        intended_path="MEMORY.md",
        disposition="saved",
        reason="current_location_unconfirmed",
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
    )
    expected = outcome.model_dump(mode="json")
    if not revision:
        del expected["delivery_revision"]
    del expected["proposals"][0]["duplicate_of"]
    del expected["proposals"][2]["duplicate_of"]
    expected.update(
        validated_extracted_count=3,
        new_proposal_count=2,
        duplicate_count=1,
        saved_count=1,
        unsaved_count=0,
        unconfirmed_count=1,
        manual_action_count=1,
        new_review_items_emitted=2,
        save_status="unconfirmed",
    )

    assert json.dumps(outcome.payload()) == json.dumps(expected)


def test_candidate_validation_stops_before_inspecting_later_evidence(
    packet, identity, tmp_path
):
    oversized = LessonProposal(
        title="Verify",
        body="é" * 18_000,
        evidence_ids=(packet.evidence[0].evidence_id,),
    )
    missing = LessonProposal(title="Second", body="Verify", evidence_ids=("unknown",))

    with pytest.raises(ValueError, match="Complete extracted lesson exceeds"):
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


def test_prior_duplicate_wins_over_conflict_and_existing_section_wins_over_both(
    packet, identity, tmp_path
):
    candidate = LessonProposal(
        title="Verify",
        body="Verify the lease.",
        evidence_ids=(packet.evidence[0].evidence_id,),
        conflicts_with_current_memory=True,
    )
    document = lesson_document(candidate, candidate)
    target = tmp_path / "MEMORY.md"

    first, second = classify_candidates(document, packet, (), target, identity)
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
        lesson_document(earlier, candidate), packet, sections, target, identity
    )
    assert (prior.disposition, prior.reason) == (
        "unsaved",
        "conflicting_current_memory",
    )
    assert (chosen.disposition, chosen.reason) == ("duplicate", "already_present")
    assert chosen.actual_paths == (str(tmp_path / "existing.md"),)
    assert chosen.duplicate_of is None

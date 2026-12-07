from dataclasses import replace
from unittest.mock import MagicMock

from tests.experiments.memory.record_reference.candidates import LessonProposal
from tests.experiments.memory.record_reference.fixtures import accepted_snapshot
from tests.experiments.memory.record_reference.models import MemorySnapshot
from tests.experiments.memory.record_reference.rendering import render_selection
from tests.helpers.hybrid_memory import role_for, select_fixture


def test_complete_oversized_bundle_is_skipped_for_later_fit():
    role = role_for(
        accepted_snapshot(
            LessonProposal(
                title="Retry",
                body="x" * 9000,
                qualifications=("Never retry unsafe operations",),
            ),
            LessonProposal(title="Small retry", body="Retry once"),
        ),
        "retry",
    )
    scores = {
        window.window_id: 10.0
        if window.record_id == role.index.inventory.revisions[0][0]
        else 1.0
        for window in role.index.inventory.windows
    }
    selection = select_fixture(role, scores)
    assert [item.revision.title for item in selection.selected] == ["Small retry"]
    assert any(limit.kind == "characters" for limit in selection.limits)
    assert "historical evidence" in selection.rendered
    assert "authoritative project guidance" in selection.rendered


def test_exact_fit_and_record_limit_preserve_complete_bundle():
    role = role_for(
        accepted_snapshot(
            LessonProposal(
                title="Retry",
                body="Retry once",
                qualifications=("Only safe operations",),
            ),
            LessonProposal(title="Other", body="Retry twice"),
        ),
        "retry",
        max_records=1,
    )
    first = select_fixture(role)
    assert first.statistics is not None
    assert first.statistics.record_count == 2
    assert [(row.term, row.documents) for row in first.statistics.frequencies] == [
        ("retry", 2)
    ]
    assert {(row.record_id, row.kind) for row in first.statistics.lengths} == {
        (item.record_id, entry.window.kind)
        for item in first.selected
        for entry in item.windows
    }
    exact = select_fixture(replace(role, max_chars=len(first.rendered)))
    assert exact.selected == first.selected
    assert exact.rendered_chars == exact.max_chars
    assert any(limit.kind == "record" for limit in exact.limits)
    assert exact.rendered == render_selection(exact.selected)
    too_small = select_fixture(replace(role, max_chars=2))
    assert not too_small.rendered and any(
        limit.kind == "characters" for limit in too_small.limits
    )


def test_no_admitted_match_never_injects_lexical_overlap():
    role = role_for(
        accepted_snapshot(LessonProposal(title="Retry", body="Retry")), "retry"
    )
    selection = select_fixture(role, {})
    assert not selection.selected and not selection.rendered
    assert selection.statistics is None
    assert "admission" in selection.omissions[-1]


def test_admitting_multiple_facets_only_scans_full_frequencies_for_the_receipt(
    monkeypatch,
):
    role = role_for(
        accepted_snapshot(
            LessonProposal(title="Inspect config", body="Rotate credentials.")
        ),
        "Inspect config. Rotate credentials.",
    )
    statistics = role.index.statistics
    frequencies = MagicMock()
    frequencies.__iter__.side_effect = statistics.frequencies.__iter__
    monkeypatch.setitem(vars(statistics), "frequencies", frequencies)

    selection = select_fixture(role)

    assert selection.selected and len(selection.query.facets) == 2
    assert frequencies.__iter__.call_count <= 1


def test_five_and_sixteen_guards_share_character_budget():
    snapshot = MemorySnapshot(
        records=tuple(
            accepted_snapshot(LessonProposal(title=f"Retry {i}", body="Retry")).records[
                0
            ]
            for i in range(17)
        )
    )
    role = role_for(snapshot, "retry")
    five = select_fixture(role)
    sixteen = select_fixture(replace(role, max_records=16))
    assert len(five.selected) == 5
    assert 5 < len(sixteen.selected) <= 16
    assert five.max_chars == sixteen.max_chars == 8000
    assert len(sixteen.rendered) <= 8000


def test_corrected_lesson_keeps_complete_conditions_with_merged_retained_evidence():
    from tests.experiments.memory.record_reference.fixtures import lesson_document
    from tests.experiments.memory.record_reference.lifecycle import (
        Decision,
        accept_batch,
        import_candidates,
    )
    from tests.experiments.memory.record_reference.models import ProposalProvenance
    from tests.helpers.memory import evidence_receipt

    snapshot = accepted_snapshot(
        LessonProposal(title="Old rule", body="Trust prior output")
    )
    old = snapshot.records[0]
    excerpt = "Archived wrong output\r\n" * 100
    evidence = evidence_receipt(excerpt)
    snapshot, identities = import_candidates(
        snapshot,
        lesson_document(
            LessonProposal(
                title="Corrected rule",
                body="Do not trust that old output.",
                qualifications=(
                    "Check the current version, even when the old output says success.",
                ),
                evidence_ids=(evidence.evidence_id,),
                corrects_record=old.record_id,
                expected_accepted_revision=old.accepted_revision,
            )
        ),
        ProposalProvenance(author="human", source_identity="correction"),
        {evidence.evidence_id: evidence},
    )
    identity = identities.candidates[0]
    snapshot = accept_batch(
        snapshot,
        (
            Decision(
                identity.record_id,
                identity.revision_id,
                identity.candidate_digest,
                identity.expected_accepted_revision,
                "accept",
            ),
        ),
    )
    role = role_for(snapshot, "archived wrong output")
    scores = {
        window.window_id: 1.0
        for window in role.index.inventory.windows
        if window.kind == "evidence"
    }
    from tests.experiments.memory.record_reference.retrieval import build_rerank_request
    from tests.helpers.hybrid_memory import IDENTITY, fusion_for

    request = build_rerank_request((fusion_for(role),), IDENTITY)
    evidence_ids = set(scores)
    assert all(
        evidence.qualifications[0] in pair.passage
        for pair in request.pairs
        if pair.window_id in evidence_ids
    )
    selected = select_fixture(role, scores)
    assert len(selected.selected) == 1
    assert selected.selected[0].revision.body in selected.rendered
    assert selected.selected[0].revision.qualifications[0] in selected.rendered
    assert selected.rendered.count(excerpt) == 1
    assert selected.rendered.count("Retained evidence e-source") == 1
    assert "Trust prior output" not in selected.rendered


def test_complementary_facets_precede_higher_single_facet_score():
    from crewplane.core.memory.scoring import PairScore
    from tests.experiments.memory.record_reference.retrieval import (
        build_rerank_request,
        select_role,
    )
    from tests.helpers.hybrid_memory import IDENTITY, fusion_for, rerank_result

    role = role_for(
        accepted_snapshot(
            LessonProposal(title="Broad", body="alpha beta"),
            LessonProposal(title="Narrow", body="alpha"),
        ),
        "alpha. beta.",
    )
    fusion = fusion_for(role)
    request = build_rerank_request((fusion,), IDENTITY)
    windows = {window.window_id: window for window in role.index.inventory.windows}
    broad = role.index.inventory.revisions[0][0]
    first = role.query.facets[0].facet_id
    scores = tuple(
        PairScore(
            pair_id=pair.pair_id,
            score=1.0
            if windows[pair.window_id].record_id == broad
            else (10.0 if pair.facet_id == first else -1.0),
        )
        for pair in request.pairs
    )
    result = rerank_result(request).model_copy(update={"scores": scores})
    selected = select_role(fusion, request, result)
    assert [item.revision.title for item in selected.selected] == ["Broad", "Narrow"]


def test_redundancy_discount_only_penalizes_overlapping_original_source():
    import pytest

    from tests.experiments.memory.record_reference.selection_validation import (
        overlap_adjusted_score,
    )

    role = role_for(
        accepted_snapshot(
            LessonProposal(
                title="Retry", body="Retry " * 500, qualifications=("Retry " * 500,)
            )
        ),
        "retry",
    )
    body = tuple(
        window for window in role.index.inventory.windows if window.kind == "body"
    )
    qualification = next(
        window
        for window in role.index.inventory.windows
        if window.kind == "qualifications"
    )
    assert overlap_adjusted_score(((body[0], 0.05), (body[1], 0.05))) == pytest.approx(
        0.05 + 0.05 * 1000 / 1200
    )
    assert overlap_adjusted_score(((body[0], 0.05), (body[0], 0.05))) == 0.05
    assert overlap_adjusted_score(((body[0], 0.05), (qualification, 0.05))) == 0.1
    assert overlap_adjusted_score(((body[0], 0.05), (body[2], 0.05))) == 0.1

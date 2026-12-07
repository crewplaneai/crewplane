from __future__ import annotations

import pytest
from pydantic import ValidationError

from tests.experiments.memory.record_reference.candidates import LessonProposal
from tests.experiments.memory.record_reference.fixtures import (
    accepted_snapshot,
    lesson_document,
)
from tests.experiments.memory.record_reference.lifecycle import (
    Decision,
    accept_batch,
    import_candidates,
)
from tests.experiments.memory.record_reference.models import (
    MemorySnapshot,
    ProposalProvenance,
)
from tests.experiments.memory.record_reference.sources import (
    SourceInventory,
    SourceUnit,
    SourceWindow,
    build_inventory,
    merge_ranges,
)
from tests.helpers.memory import evidence_receipt


def test_windows_preserve_exact_unicode_and_crlf_source_ranges():
    text = "aé\r\n" * 800
    inventory = build_inventory(
        accepted_snapshot(LessonProposal(title="Title", body=text))
    )
    windows = [window for window in inventory.windows if window.kind == "body"]
    assert [(window.start, window.end) for window in windows] == [
        (0, 1200),
        (1000, 2200),
        (2000, 3200),
    ]
    assert all(window.text == text[window.start : window.end] for window in windows)
    assert merge_ranges(tuple((window.start, window.end) for window in windows)) == (
        (0, len(text)),
    )
    assert len({window.window_id for window in windows}) == 3
    assert SourceInventory.model_validate_json(inventory.model_dump_json()) == inventory


def test_only_current_accepted_pointer_contributes():
    snapshot = accepted_snapshot(LessonProposal(title="Old", body="obsolete"))
    record = snapshot.records[0]
    changed, identities = import_candidates(
        snapshot,
        lesson_document(
            LessonProposal(
                title="New",
                body="corrected",
                corrects_record=record.record_id,
                expected_accepted_revision=record.accepted_revision,
            )
        ),
        ProposalProvenance(author="human", source_identity="correction"),
        {},
    )
    assert {source.text for source in build_inventory(changed).sources} == {
        "Old",
        "obsolete",
    }
    identity = identities.candidates[0]
    changed = accept_batch(
        changed,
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
    assert {source.text for source in build_inventory(changed).sources} == {
        "New",
        "corrected",
    }
    assert len(build_inventory(changed).revisions) == 1
    assert build_inventory(MemorySnapshot()).windows == ()


def test_retained_evidence_not_provenance_is_searchable():
    evidence = evidence_receipt("Original\r\nwrong result")
    snapshot, identities = import_candidates(
        MemorySnapshot(),
        lesson_document(
            LessonProposal(
                title="Correction",
                body="Do not trust prior result",
                qualifications=("Only for version 2",),
                evidence_ids=(evidence.evidence_id,),
            )
        ),
        ProposalProvenance(author="human", source_identity="provenance-only"),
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
                None,
                "accept",
            ),
        ),
    )
    inventory = build_inventory(snapshot)
    source = next(source for source in inventory.sources if source.kind == "evidence")
    assert source.text == evidence.excerpt
    assert source.field_id == evidence.evidence_id
    assert not any(
        evidence.source_locator in source.text for source in inventory.sources
    )
    assert not any("provenance-only" in source.text for source in inventory.sources)
    assert inventory.revisions[0][1].body == "Do not trust prior result"


def test_tampered_range_source_and_digest_are_rejected():
    inventory = build_inventory(
        accepted_snapshot(LessonProposal(title="Title", body="body"))
    )
    source = inventory.sources[0]
    with pytest.raises(ValidationError, match="digest"):
        SourceUnit.model_validate({**source.model_dump(), "text": "wrong"})
    window = inventory.windows[0]
    with pytest.raises(ValidationError, match="range"):
        SourceWindow.model_validate({**window.model_dump(), "end": 100})
    bad = window.model_copy(update={"text": "xxxxx"})
    with pytest.raises(ValidationError, match="retained source"):
        SourceInventory(
            revisions=inventory.revisions, sources=inventory.sources, windows=(bad,)
        )


def test_range_merging_preserves_distant_sources_and_rejects_invalid():
    assert merge_ranges(((5, 8), (1, 3), (2, 5), (10, 12))) == ((1, 8), (10, 12))
    with pytest.raises(ValueError, match="Invalid"):
        merge_ranges(((2, 2),))

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from crewplane.artifacts.atomic import json_bytes
from tests.experiments.memory.inputs import (
    History,
    Turn,
    convert_history,
    read_history,
    recover_turn_texts,
)
from tests.experiments.memory.overlap_query import QueryContribution, build_query
from tests.experiments.memory.overlap_reference import select_memory
from tests.experiments.memory.record_reference.bounds import (
    RECORD_LIMIT_BYTES,
    STORE_LIMIT_BYTES,
)
from tests.experiments.memory.record_reference.candidates import LessonProposal
from tests.experiments.memory.record_reference.fixtures import lesson_document
from tests.experiments.memory.record_reference.lifecycle import (
    Decision,
    accept_batch,
    import_candidates,
)
from tests.experiments.memory.record_reference.models import (
    MemorySnapshot,
    ProposalProvenance,
)
from tests.helpers.memory import evidence_receipt
from tests.helpers.platforms import requires_project_memory


def test_conversion_preserves_both_speakers_dates_order_and_exact_text():
    history = History(
        "history-1",
        (
            Turn("user", " Café\r\n\tDo not use old state. ", "2025-02-03"),
            Turn("assistant", "Use cafe\u0301 instead.\n", None),
            Turn("user", "", "date-as-authored"),
        ),
    )
    converted = convert_history(history)
    assert recover_turn_texts(converted) == tuple(turn.text for turn in history.turns)
    assert converted == convert_history(history)
    for record, turn in zip(converted.snapshot.records, history.turns, strict=True):
        assert f"Speaker: {turn.speaker}\n" in record.revisions[0].body
        if turn.source_date is not None:
            assert f"Source date: {turn.source_date}\n" in record.revisions[0].body
    assert converted.capacity.blocking_overflow is None
    assert converted.require_production_snapshot() == converted.snapshot
    assert converted.capacity.store_bytes == len(
        json_bytes(converted.snapshot.model_dump(mode="json"))
    )


def test_large_turn_splits_without_trimming_or_unicode_normalization():
    text = ('\r\n"\\É🙂' * 9000) + "last character"
    converted = convert_history(
        History("large-turn", (Turn("user", text, "source date"),))
    )
    assert len(converted.snapshot.records) > 1
    assert max(converted.capacity.record_bytes) <= RECORD_LIMIT_BYTES
    assert recover_turn_texts(converted) == (text,)
    assert all(source.end > source.start for source in converted.source_slices)
    assert converted.source_slices[-1].end == len(text)


def test_conversion_excludes_labels_questions_and_annotations_from_export():
    payload = {
        "history_id": "unlabelled",
        "question": "secret evaluation query",
        "answer": "secret oracle answer",
        "evidence": ["secret annotation"],
        "turns": [
            {"speaker": "user", "text": "original dialogue", "answer": "secret label"},
            {"speaker": "assistant", "text": "original reply"},
        ],
    }
    converted = convert_history(read_history(payload))
    assert recover_turn_texts(converted) == ("original dialogue", "original reply")
    assert b"secret" not in json_bytes(converted.snapshot.model_dump(mode="json"))
    with pytest.raises(ValueError, match="text must be a string"):
        read_history(
            {"history_id": "wrong", "turns": [{"speaker": "user", "text": 123}]}
        )


def test_full_history_store_overflow_is_blocked_not_trimmed():
    history = History(
        "overfull",
        tuple(
            Turn("user" if index % 2 == 0 else "assistant", "x" * 30000)
            for index in range(600)
        ),
    )
    converted = convert_history(history)
    assert converted.capacity.store_bytes > STORE_LIMIT_BYTES
    assert converted.capacity.blocking_overflow is not None
    assert recover_turn_texts(converted) == tuple(turn.text for turn in history.turns)
    with pytest.raises(ValueError, match="store exceeds"):
        converted.require_production_snapshot()


def test_conversion_rejects_unrepresentable_metadata_and_invalid_source_ranges():
    with pytest.raises(ValueError, match="metadata cannot fit"):
        convert_history(
            History("bad-metadata", (Turn("x" * RECORD_LIMIT_BYTES, "body"),))
        )
    converted = convert_history(History("range", (Turn("user", "exact"),)))
    tampered = replace(
        converted, source_slices=(replace(converted.source_slices[0], end=1),)
    )
    with pytest.raises(ValueError, match="ranges are inconsistent"):
        recover_turn_texts(tampered)
    with pytest.raises(ValueError, match="nonempty"):
        History("", ())


def test_frozen_overlap_reference_keeps_original_evidence_locator_behavior():
    evidence = evidence_receipt()
    snapshot, identities = import_candidates(
        MemorySnapshot(),
        lesson_document(
            LessonProposal(
                title="Ocean", body="Tides.", evidence_ids=(evidence.evidence_id,)
            )
        ),
        ProposalProvenance(author="human", source_identity="baseline-test"),
        {evidence.evidence_id: evidence},
    )
    item = identities.candidates[0]
    snapshot = accept_batch(
        snapshot,
        (
            Decision(
                item.record_id, item.revision_id, item.candidate_digest, None, "accept"
            ),
        ),
    )
    query = build_query(
        (
            QueryContribution(
                kind="literal", source="task", text=evidence.source_locator
            ),
        )
    )
    selected = select_memory(snapshot, "task", "executor", query)
    assert selected.selected
    assert selected.selected[0].score[2] > 0
    assert evidence.excerpt not in selected.rendered


@requires_project_memory
def test_comparison_reports_overlap_baseline_for_cold_and_changed_workloads():
    from tests.experiments.memory.compare_markdown import HERE, overlap_baseline

    workload = json.loads((HERE / "markdown-comparison.json").read_bytes())
    report = json.loads((HERE / "markdown-results.json").read_bytes())

    assert report["baseline"] == {
        "base_commit": "876347bedceb127cc740ef0f4bfcc042e7f28be3",
        "scorer": "record-overlap",
    }
    for phase, sample in zip(
        ("cold", "changed"), report["measurements"][:2], strict=True
    ):
        assert sample["phase"] == phase
        expected, _ = overlap_baseline(workload, phase)
        reported = [
            {key: value for key, value in row.items() if key != "encoder_tokens"}
            for row in sample["variants"]["original"]
        ]
        assert reported == expected

    cold, changed = (
        {row["query"]: row for row in sample["variants"]["original"]}
        for sample in report["measurements"][:2]
    )
    assert "XML feed importer" in cold["deleted"]["selected"]
    assert not changed["deleted"]["selected"]
    assert "Use a batch of 18" in cold["version"]["rendered"]
    assert "Use a batch of 12" in changed["version"]["rendered"]

from __future__ import annotations

import math

import pytest
from pydantic import ValidationError

from tests.experiments.memory.record_reference.candidates import LessonProposal
from tests.experiments.memory.record_reference.fixtures import accepted_snapshot
from tests.experiments.memory.record_reference.lexical import (
    LexicalStatistics,
    build_lexical_index,
    frozen_bm25,
    identifier_candidates,
    lexical_candidates,
    occurrences,
)
from tests.experiments.memory.record_reference.models import MemorySnapshot
from tests.experiments.memory.record_reference.sources import build_inventory


def test_repeated_occurrences_and_identifier_components():
    assert occurrences("retry retry") == ("retry", "retry")
    assert occurrences("CAFÉ cafe\u0301") == ("café", "café")
    assert occurrences("src/FooBar.py") == ("src/foobar.py", "src", "foo", "bar", "py")
    assert occurrences("ｓｒｃ／ＦｏｏＢａｒ．ｐｙ") == occurrences("src/FooBar.py")
    assert occurrences("．．／" * 100 + " tail") == ("tail",)
    assert occurrences("the and") == ()


@pytest.mark.parametrize("body", ["が", "か\u3099"])
def test_bm25_indexes_canonically_equivalent_source_text(body):
    index = build_lexical_index(
        build_inventory(accepted_snapshot(LessonProposal(title="Lesson", body=body)))
    )
    assert occurrences(body) == ("が",)
    (match,) = lexical_candidates(index, ("が",))
    window = next(
        item for item in index.inventory.windows if item.window_id == match.window_id
    )
    assert (window.text, window.start, window.end) == (body, 0, len(body))
    assert index.occurrences[match.window_id]["が"] == 1


def test_bm25_matches_hand_calculation_and_frozen_recomputation():
    inventory = build_inventory(
        accepted_snapshot(
            LessonProposal(title="First", body="retry retry"),
            LessonProposal(title="Second", body="retry timeout"),
        )
    )
    index = build_lexical_index(inventory)
    scores = lexical_candidates(index, ("retry", "retry"))
    expected = math.log1p(0.5 / 2.5) * 2 * 2.2 / (2 + 1.2)
    assert scores[0].score == pytest.approx(expected)
    window = next(
        window
        for window in inventory.windows
        if window.window_id == scores[0].window_id
    )
    assert (
        frozen_bm25(index, window, ("retry",)).score(index.statistics)
        == scores[0].score
    )
    assert index.statistics.record_count == 2
    assert {entry.term: entry.documents for entry in index.statistics.frequencies}[
        "retry"
    ] == 2
    assert lexical_candidates(index, ("unseen",)) == ()


def test_windows_do_not_inflate_document_frequencies_or_manufacture_tokens():
    inventory = build_inventory(
        accepted_snapshot(LessonProposal(title="Title", body="long_identifier" * 180))
    )
    index = build_lexical_index(inventory)
    assert len(inventory.windows) > 1
    assert all(entry.documents == 1 for entry in index.statistics.frequencies)
    # A token longer than a window is unavailable, never silently shortened.
    assert lexical_candidates(index, ("long_identifier",)) == ()
    assert identifier_candidates(index, ("long_identifier",)) == ()


def test_empty_corpus_and_empty_fields():
    index = build_lexical_index(build_inventory(MemorySnapshot()))
    assert index.statistics.record_count == 0
    assert all(entry.length == 0 for entry in index.statistics.averages)
    assert lexical_candidates(index, ("retry",)) == ()
    assert identifier_candidates(index, ("src/retry.py",)) == ()
    index = build_lexical_index(
        build_inventory(accepted_snapshot(LessonProposal(title="Title", body="body")))
    )
    assert {entry.kind: entry.length for entry in index.statistics.averages}[
        "tags"
    ] == 0


def test_exact_identifier_is_not_component_match():
    index = build_lexical_index(
        build_inventory(
            accepted_snapshot(LessonProposal(title="Paths", body="src/retry.py retry"))
        )
    )
    assert len(identifier_candidates(index, ("src/retry.py",))) == 1
    assert identifier_candidates(index, ("retry",)) == ()
    assert identifier_candidates(index, ("other/retry.py",)) == ()
    assert lexical_candidates(index, ("retry",))
    assert lexical_candidates(index, ("test-author",)) == ()


def test_bounds_and_ties_are_deterministic():
    snapshot = MemorySnapshot(
        records=tuple(
            accepted_snapshot(
                LessonProposal(title=f"Title {i}", body="src/retry.py")
            ).records[0]
            for i in range(70)
        )
    )
    index = build_lexical_index(build_inventory(snapshot))
    scores = lexical_candidates(index, ("retry",))
    assert len(scores) == 64
    assert [entry.window_id for entry in scores] == sorted(
        entry.window_id for entry in scores
    )
    exact = identifier_candidates(index, ("src/retry.py",))
    assert len(exact) == 16
    assert [entry.window_id for entry in exact] == sorted(
        entry.window_id for entry in exact
    )


def test_frozen_statistics_reject_impossible_values():
    statistics = build_lexical_index(
        build_inventory(accepted_snapshot(LessonProposal(title="Title", body="retry")))
    ).statistics
    payload = statistics.model_dump()
    payload["frequencies"][0]["documents"] = 2
    with pytest.raises(ValidationError, match="exceeds corpus"):
        LexicalStatistics.model_validate(payload)
    payload = statistics.model_dump()
    payload["averages"][0]["length"] = math.inf
    with pytest.raises(ValidationError):
        LexicalStatistics.model_validate(payload)

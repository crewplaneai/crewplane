"""Bound relative-prefix query and scoring work in a test-owned subprocess."""

from __future__ import annotations

import sys

from crewplane.core.memory.query import MAX_QUERY_CHARS, QueryContribution, build_query
from tests.experiments.memory.record_reference.bounds import enforce_bounds
from tests.experiments.memory.record_reference.candidates import LessonProposal
from tests.experiments.memory.record_reference.fixtures import accepted_snapshot
from tests.experiments.memory.record_reference.lexical import (
    RetrievalCorpus,
    build_lexical_index,
    lexical_candidates,
)
from tests.experiments.memory.record_reference.models import MemorySnapshot
from tests.experiments.memory.record_reference.retrieval import (
    RoleRetrieval,
    empty_selection,
)
from tests.experiments.memory.record_reference.sources import build_inventory


def check_query(prefix: str) -> None:
    task = QueryContribution(kind="literal", source="task", text="Inspect")
    for count in (10000, 11000):
        content = prefix * count
        query = build_query(
            (task, QueryContribution(kind="file", source="context", text=content))
        )
        assert query.terms == ("inspect",) and not query.identifiers
        assert query.examined_chars == min(
            MAX_QUERY_CHARS, len(task.text) + len(content)
        )
        selection = empty_selection(
            RoleRetrieval(
                RetrievalCorpus(MemorySnapshot()),
                "work",
                "executor",
                query,
            )
        )
        assert not selection.selected and not selection.rendered
    assert query.contributions[-1].text.endswith(".")
    assert any("character limit" in item.reason for item in query.exclusions)


def check_accepted(prefix: str) -> None:
    count = 10000 if prefix == "../" else 7000
    snapshot = accepted_snapshot(
        *(
            LessonProposal(title="Unrelated", body=prefix * count + tail)
            for tail in ("", "..")
        )
    )
    enforce_bounds(snapshot)
    task = QueryContribution(kind="literal", source="task", text="Inspect")
    index = build_lexical_index(build_inventory(snapshot))
    assert lexical_candidates(index, build_query((task,)).terms) == ()


if __name__ == "__main__":
    prefix, source = sys.argv[1:]
    if source == "query":
        check_query(prefix)
    else:
        check_accepted(prefix)

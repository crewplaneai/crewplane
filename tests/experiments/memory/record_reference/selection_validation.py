"""Frozen integrity checks; these do not prove learned relevance or exhaustive recall."""

from __future__ import annotations

from collections.abc import Iterator
from typing import TYPE_CHECKING

from crewplane.core.memory.query import LEXICAL_TERM_LIMIT_REASON, build_query
from crewplane.core.memory.scoring import SOURCE_WINDOW_PREFIX, RerankPair, ScoringText

from .lexical import build_lexical_index, frozen_bm25
from .models import digest_payload
from .rendering import render_selection
from .sources import (
    SourceInventory,
    SourceWindow,
    merge_ranges,
    revision_sources,
    windows_for_source,
)

if TYPE_CHECKING:
    from .selection import (
        BoundTokenOmission,
        FrozenTokenOmission,
        MemorySelection,
        SelectedMemory,
    )


def validate_selection(selection: MemorySelection) -> None:
    query = selection.query
    reconstructed = build_query(query.contributions)
    # Only lexical omissions can be reconstructed from the retained prefixes.
    lexical_exclusions = tuple(
        item for item in query.exclusions if item.reason == LEXICAL_TERM_LIMIT_REASON
    )
    if (
        query.examined_chars != reconstructed.examined_chars
        or query.semantic_payload() != reconstructed.semantic_payload()
        or lexical_exclusions != reconstructed.exclusions
    ):
        raise ValueError(
            "Memory query disagrees with its frozen eligible contributions."
        )
    if len({item.record_id for item in selection.selected}) != len(selection.selected):
        raise ValueError("A memory record can be selected only once per role.")
    if (
        len(selection.selected) > selection.max_records
        or len(selection.rendered) > selection.max_chars
    ):
        raise ValueError("Memory selection exceeds recall limits.")
    if selection.rendered_chars != len(
        selection.rendered
    ) or selection.rendered != render_selection(selection.selected):
        raise ValueError(
            "Memory selection rendering disagrees with complete frozen bundles."
        )
    if (selection.numerical_identity is None) != (
        selection.numerical_environment is None
    ):
        raise ValueError("Numerical identities must include the actual environment.")
    if (selection.numerical_identity is None) != (
        selection.scored_corpus_digest is None
    ):
        raise ValueError("Numerical scoring requires a bound memory corpus.")
    if selection.selected and (
        selection.numerical_identity is None or selection.statistics is None
    ):
        raise ValueError(
            "Selected memory requires bound numerical and lexical evidence."
        )
    if sum(len(item.windows) for item in selection.selected) > 128:
        raise ValueError("Selected window count exceeds the fused pool bound.")
    if (
        selection.numerical_identity is not None
        and selection.numerical_environment is not None
        and (
            selection.numerical_environment.onnxruntime,
            selection.numerical_environment.numpy,
            selection.numerical_environment.tokenizers,
            selection.numerical_environment.onnx,
        )
        != (
            selection.numerical_identity.onnxruntime_version,
            selection.numerical_identity.numpy_version,
            selection.numerical_identity.tokenizers_version,
            selection.numerical_identity.onnx_version,
        )
    ):
        raise ValueError("Numerical runtime identity mismatch.")
    _validate_tokenizer_omissions(selection)
    covered: set[str] = set()
    remaining = list(selection.selected)
    for item in selection.selected:
        expected = min(
            remaining, key=lambda candidate: bundle_order(candidate, covered)
        )
        if item != expected:
            raise ValueError("Memory selection is not in deterministic coverage order.")
        _validate_bundle(item, selection)
        covered.update(facet_ids(item))
        remaining.remove(item)


def _validate_tokenizer_omissions(selection: MemorySelection) -> None:
    facets = {facet.facet_id: facet.text for facet in selection.query.facets}
    seen: set[tuple[str, str]] = set()
    windows: set[str] = set()
    for limit in selection.limits:
        for omission in limit.token_omissions:
            if omission.phase == "reranker-pair":
                window_id = omission.window.window_id
                if window_id in windows:
                    raise ValueError("Duplicate omitted reranker window.")
                windows.add(window_id)
            for observation, numerical_input in _omitted_inputs(
                omission, selection.role, facets
            ):
                key = (omission.phase, observation.input_id)
                if key in seen or selection.numerical_identity is None:
                    raise ValueError(
                        "Tokenizer omission requires unique numerical input bindings."
                    )
                seen.add(key)
                expected_id = (
                    numerical_input.pair_id
                    if isinstance(numerical_input, RerankPair)
                    else numerical_input.input_id
                )
                if (
                    observation.input_id != expected_id
                    or observation.input_digest
                    != digest_payload(numerical_input.model_dump(mode="json"))
                ):
                    raise ValueError(
                        "Tokenizer omission disagrees with its complete frozen input binding."
                    )


def _omitted_inputs(
    omission: FrozenTokenOmission, role: str, facets: dict[str, str]
) -> Iterator[tuple[BoundTokenOmission, ScoringText | RerankPair]]:
    def facet_text(facet_id: str) -> str:
        if facet_id not in facets:
            raise ValueError("Tokenizer omission names an unknown query facet.")
        return facets[facet_id]

    if omission.phase == "encoder-facet":
        yield (
            omission,
            ScoringText(input_id=omission.facet_id, text=facet_text(omission.facet_id)),
        )
        return
    _validate_omitted_window(omission.window)
    window_id = omission.window.window_id
    if omission.phase == "encoder-window":
        yield omission, ScoringText(input_id=window_id, text=omission.window.text)
        return
    if not omission.passage.endswith(SOURCE_WINDOW_PREFIX + omission.window.text):
        raise ValueError("Omitted reranker passage disagrees with its source window.")
    role_id = digest_payload((omission.node_id, role))
    for pair in omission.pairs:
        yield (
            pair,
            RerankPair(
                pair_id=digest_payload((role_id, pair.facet_id, window_id)),
                role_id=role_id,
                facet_id=pair.facet_id,
                window_id=window_id,
                query=facet_text(pair.facet_id),
                passage=omission.passage,
            ),
        )


def _validate_omitted_window(window: SourceWindow) -> None:
    if window.source_id != digest_payload(
        (
            window.record_id,
            window.revision_id,
            window.kind,
            window.field_id,
            window.source_digest,
        )
    ):
        raise ValueError(
            "Tokenizer omission source identity disagrees with its frozen owner."
        )


def facet_ids(item: SelectedMemory) -> set[str]:
    return {support.facet_id for window in item.windows for support in window.support}


def bundle_order(
    item: SelectedMemory, covered: set[str]
) -> tuple[int, float, float, str]:
    return (
        -len(facet_ids(item) - covered),
        -max(
            support.rerank_score
            for window in item.windows
            for support in window.support
        ),
        -overlap_adjusted_score(
            tuple((entry.window, entry.fusion_score) for entry in item.windows)
        ),
        item.record_id,
    )


def overlap_adjusted_score(entries: tuple[tuple[SourceWindow, float], ...]) -> float:
    """Discount repeated source coverage without merging distinct accounts."""
    covered: dict[str, tuple[tuple[int, int], ...]] = {}
    score = 0.0
    for window, contribution in sorted(
        entries,
        key=lambda item: (-item[1], item[0].source_id, item[0].start, item[0].end),
    ):
        ranges = covered.get(window.source_id, ())
        overlap = sum(
            max(0, min(end, window.end) - max(start, window.start))
            for start, end in ranges
        )
        score += contribution * (1 - overlap / (window.end - window.start))
        covered[window.source_id] = merge_ranges((*ranges, (window.start, window.end)))
    return score


def _validate_bundle(item: SelectedMemory, selection: MemorySelection) -> None:
    sources = revision_sources(item.record_id, item.revision)
    windows = {
        window.window_id: window
        for source in sources
        for window in windows_for_source(source)
    }
    if item.revision.disposition != "accepted":
        raise ValueError("Memory bundle requires an accepted revision.")
    if len({entry.window.window_id for entry in item.windows}) != len(item.windows):
        raise ValueError("Duplicate selected source window.")
    index = build_lexical_index(
        SourceInventory(
            revisions=((item.record_id, item.revision),),
            sources=sources,
            windows=tuple(windows.values()),
        )
    )
    if selection.statistics is not None:
        source_lengths = {row.kind: row.length for row in index.statistics.lengths}
        if any(
            row.length != source_lengths[row.kind]
            for row in selection.statistics.lengths
            if row.record_id == item.record_id
        ):
            raise ValueError(
                "Frozen BM25 field length disagrees with retained source text."
            )
    facets = {facet.facet_id: facet for facet in selection.query.facets}
    for entry in item.windows:
        if windows.get(entry.window.window_id) != entry.window:
            raise ValueError("Selected window disagrees with complete accepted source.")
        if len({support.facet_id for support in entry.support}) != len(entry.support):
            raise ValueError("Duplicate facet support.")
        for support in entry.support:
            if support.facet_id not in facets:
                raise ValueError("Selected support names an unknown query facet.")
            if (
                selection.numerical_identity is None
                or support.rerank_score
                < selection.numerical_identity.admission_threshold
            ):
                raise ValueError(
                    "Selected window does not pass prepared admission policy."
                )
            if (
                support.lexical_evidence.window_id != entry.window.window_id
                or support.lexical_evidence.record_id != item.record_id
                or support.lexical_evidence.kind != entry.window.kind
            ):
                raise ValueError("Frozen BM25 evidence is not bound to its source.")
            expected = frozen_bm25(index, entry.window, facets[support.facet_id].terms)
            if support.lexical_evidence != expected:
                raise ValueError(
                    "Frozen BM25 occurrences disagree with retained source text."
                )
            if not {term.term for term in support.lexical_evidence.terms} <= set(
                facets[support.facet_id].terms
            ):
                raise ValueError("Frozen BM25 evidence contains an unqueried term.")
            if (
                selection.statistics is None
                or support.lexical_evidence.score(selection.statistics)
                != support.lexical_score
            ):
                raise ValueError("Frozen BM25 score disagrees with corpus statistics.")

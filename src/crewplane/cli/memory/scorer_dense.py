"""Assemble dense corpus vectors and rank encoded facets for the local scorer."""

from __future__ import annotations

import base64
from typing import Any

from crewplane.core.memory.models import digest_payload
from crewplane.core.memory.policy import DENSE_LIMIT
from crewplane.core.memory.scoring import (
    DenseRanking,
    DenseRequest,
    ScoredCandidate,
    SectionVector,
)


def prepare_dense_corpus(
    request: DenseRequest, window_ids: tuple[str, ...], windows: Any, numpy: Any
) -> tuple[tuple[str, ...], Any, tuple[SectionVector, ...]]:
    """Serialize fresh rows if requested, then append reused rows for ranking."""
    model_id = digest_payload(request.identity.model_dump())
    encoded = (
        tuple(
            SectionVector(
                input_id=key,
                model=model_id,
                data=base64.b64encode(row.astype("<f4", copy=False).tobytes()).decode(
                    "ascii"
                ),
            )
            for key, row in zip(window_ids, windows, strict=True)
        )
        if request.return_vectors
        else ()
    )
    if request.reuse:
        windows = numpy.concatenate(
            (
                windows,
                numpy.stack(
                    [
                        numpy.frombuffer(item.bytes_value(), dtype="<f4")
                        for item in request.reuse
                    ]
                ),
            )
        )
        window_ids += tuple(item.input_id for item in request.reuse)
    return window_ids, windows, encoded


def rank_dense_facets(
    window_ids: tuple[str, ...], windows: Any, facet_ids: tuple[str, ...], facets: Any
) -> tuple[DenseRanking, ...]:
    """Rank each facet by score, breaking ties by window ID."""
    rankings = []
    for facet_id, vector in zip(facet_ids, facets, strict=True):
        scores = (windows @ vector).tolist()
        candidates = sorted(
            (
                ScoredCandidate(window_id=window_id, score=score)
                for window_id, score in zip(window_ids, scores, strict=True)
            ),
            key=lambda item: (-item.score, item.window_id),
        )
        rankings.append(
            DenseRanking(facet_id=facet_id, candidates=tuple(candidates[:DENSE_LIMIT]))
        )
    return tuple(rankings)

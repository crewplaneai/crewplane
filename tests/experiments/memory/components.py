"""Opt-in component comparisons, never a production scoring mode.

All variants consume the same captured role and validated dense output. Candidate
comparisons intentionally have no learned admission; their receipts are not
MemorySelection artifacts and cannot be used to execute a workflow.
"""

from dataclasses import dataclass
from typing import Literal

from crewplane.core.memory.policy import POOL_LIMIT, RESERVED_PER_LIST, RRF_CONSTANT
from crewplane.core.memory.scoring import DenseRequest, DenseResult
from tests.experiments.memory.record_reference.lexical import lexical_candidates
from tests.experiments.memory.record_reference.models import MemoryRevision
from tests.experiments.memory.record_reference.rendering import (
    FOOTER,
    HEADER,
    render_record,
)
from tests.experiments.memory.record_reference.retrieval import (
    RoleRetrieval,
    fuse_roles,
)
from tests.experiments.memory.record_reference.selection_validation import (
    overlap_adjusted_score,
)
from tests.experiments.memory.record_reference.sources import SourceWindow, merge_ranges

Variant = Literal["bm25", "dense", "fusion"]


@dataclass(frozen=True)
class Candidate:
    window: SourceWindow
    facets: frozenset[str]
    rank_score: float


@dataclass(frozen=True)
class Bundle:
    record_id: str
    revision: MemoryRevision
    candidates: tuple[Candidate, ...]

    @property
    def facets(self) -> frozenset[str]:
        return frozenset(
            facet for candidate in self.candidates for facet in candidate.facets
        )


@dataclass(frozen=True)
class Delivery:
    variant: Variant
    bundles: tuple[Bundle, ...]
    rendered: str
    max_records: int
    max_chars: int
    omitted_record_ids: tuple[str, ...]


def candidate_variants(
    role: RoleRetrieval, request: DenseRequest, result: DenseResult
) -> dict[Variant, tuple[Candidate, ...]]:
    """Compose real lexical/identifier/dense/fusion operations on identical input."""
    fusion = fuse_roles((role,), request, result)[0]
    prepared = set(result.prepared_windows)
    identifiers = role.identifier_windows(fusion.facets, prepared)
    facet_identifiers = {
        facet.facet_id: frozenset(role.query.identifiers_for_facets((facet,)))
        for facet in fusion.facets
    }
    identifier_facets = {
        identity: {
            facet_id
            for facet_id, terms in facet_identifiers.items()
            if terms & role.index.identifiers[identity]
        }
        for identity in identifiers
    }
    lexical = {
        facet.facet_id: tuple(
            item.window_id
            for item in lexical_candidates(role.index, facet.terms)
            if item.window_id in prepared
        )
        for facet in fusion.facets
    }
    dense = {
        ranking.facet_id: tuple(item.window_id for item in ranking.candidates)
        for ranking in result.rankings
        if ranking.facet_id in lexical
    }
    windows = {window.window_id: window for window in role.index.inventory.windows}
    result_variants: dict[Variant, tuple[Candidate, ...]] = {}
    for name, paths in (("bm25", (lexical,)), ("dense", (dense,))):
        scores: dict[str, float] = {}
        facets: dict[str, set[str]] = {}
        reserved = set(identifiers)
        for path in paths:
            for facet_id, identities in path.items():
                reserved.update(identities[:RESERVED_PER_LIST])
                for rank, identity in enumerate(identities, 1):
                    scores[identity] = scores.get(identity, 0.0) + 1 / (
                        RRF_CONSTANT + rank
                    )
                    facets.setdefault(identity, set()).add(facet_id)
        for rank, identity in enumerate(identifiers, 1):
            scores[identity] = scores.get(identity, 0.0) + 1 / (RRF_CONSTANT + rank)
            facets.setdefault(identity, set()).update(identifier_facets[identity])
        ordered = sorted(scores, key=lambda identity: (-scores[identity], identity))
        selected = set(reserved)
        for identity in ordered:
            if len(selected) >= POOL_LIMIT:
                break
            selected.add(identity)
        result_variants[name] = tuple(
            Candidate(windows[identity], frozenset(facets[identity]), scores[identity])
            for identity in ordered
            if identity in selected
        )
    result_variants["fusion"] = tuple(
        Candidate(
            windows[item.window_id],
            frozenset(
                facet
                for path in (lexical, dense)
                for facet, identities in path.items()
                if item.window_id in identities
            ).union(identifier_facets.get(item.window_id, ())),
            item.score,
        )
        for item in fusion.pool
    )
    return result_variants


def pack_candidates(
    role: RoleRetrieval,
    variant: Variant,
    candidates: tuple[Candidate, ...],
    max_records: int = 5,
    max_chars: int = 8000,
) -> Delivery:
    """Hold candidate ranking constant while varying only delivery budgets."""
    if max_records <= 0 or max_chars <= 0:
        raise ValueError("Comparison delivery budgets must be positive.")
    grouped: dict[str, list[Candidate]] = {}
    for candidate in candidates:
        grouped.setdefault(candidate.window.record_id, []).append(candidate)
    revisions = dict(role.index.inventory.revisions)
    remaining = [
        Bundle(identity, revisions[identity], tuple(items))
        for identity, items in grouped.items()
    ]
    chosen: list[Bundle] = []
    omitted = []
    covered: set[str] = set()
    while remaining:
        bundle = min(
            remaining,
            key=lambda item: (
                -len(item.facets - covered),
                -max(candidate.rank_score for candidate in item.candidates),
                -overlap_adjusted_score(
                    tuple(
                        (candidate.window, candidate.rank_score)
                        for candidate in item.candidates
                    )
                ),
                item.record_id,
            ),
        )
        remaining.remove(bundle)
        if (
            len(chosen) >= max_records
            or len(render_bundles((*chosen, bundle))) > max_chars
        ):
            omitted.append(bundle.record_id)
            continue
        chosen.append(bundle)
        covered.update(bundle.facets)
    return Delivery(
        variant,
        tuple(chosen),
        render_bundles(tuple(chosen)),
        max_records,
        max_chars,
        tuple(omitted),
    )


def render_bundles(bundles: tuple[Bundle, ...]) -> str:
    if not bundles:
        return ""
    result = HEADER
    for bundle in bundles:
        result += render_record(bundle.record_id, bundle.revision)
        for evidence in bundle.revision.evidence:
            ranges = merge_ranges(
                tuple(
                    (candidate.window.start, candidate.window.end)
                    for candidate in bundle.candidates
                    if candidate.window.kind == "evidence"
                    and candidate.window.field_id == evidence.evidence_id
                )
            )
            for start, end in ranges:
                result += (
                    f"Retained evidence {evidence.evidence_id} [{start}:{end}]:\n"
                    + evidence.excerpt[start:end]
                    + "\n"
                )
    return result + FOOTER

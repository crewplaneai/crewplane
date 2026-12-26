"""Source-preserving hybrid coordination; numerical execution belongs to the CLI."""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from typing import Literal

from crewplane.core.memory.policy import (
    DENSE_LIMIT,
    IDENTIFIER_LIMIT,
    LEXICAL_LIMIT,
    POOL_LIMIT,
    RESERVED_PER_LIST,
    RRF_CONSTANT,
    remaining_compilation_time,
    within_compilation_deadline,
)
from crewplane.core.memory.query import MemoryQuery, QueryFacet
from crewplane.core.memory.scoring import (
    SOURCE_WINDOW_PREFIX,
    DenseRequest,
    DenseResult,
    NumericalEnvironment,
    NumericalIdentity,
    RerankPair,
    RerankRequest,
    RerankResult,
    ScoringText,
    TokenOmission,
)

from .lexical import (
    LexicalIndex,
    RetrievalCorpus,
    ScoredWindow,
    frozen_bm25,
    identifier_candidates,
    lexical_candidates,
)
from .models import FrozenModel, digest_payload
from .rendering import render_selection
from .selection import (
    AdmittedWindow,
    EncoderFacetOmission,
    EncoderWindowOmission,
    FacetSupport,
    MemorySelection,
    OmittedRerankerPair,
    RerankerOmission,
    SelectedMemory,
    SelectionLimit,
    omitted_input_ids,
    selected_statistics,
)
from .selection_validation import bundle_order, facet_ids
from .sources import SourceWindow

__all__ = [
    "MemorySelection",
    "SelectedMemory",
    "RoleRetrieval",
    "RoleFusion",
    "build_dense_request",
    "fuse_roles",
    "build_rerank_request",
    "select_role",
    "select_reranked_roles",
    "empty_selection",
    "selection_without_rerank",
]


@dataclass(frozen=True)
class RoleRetrieval:
    corpus: RetrievalCorpus
    node_id: str
    role: Literal["executor", "reviewer"]
    query: MemoryQuery
    max_records: int = 5
    max_chars: int = 8000
    append_after_fragment_count: int = 0

    @property
    def index(self) -> LexicalIndex:
        return self.corpus.index

    @property
    def role_id(self) -> str:
        return digest_payload((self.node_id, self.role))

    @property
    def eligible(self) -> bool:
        return bool(
            self.corpus.has_accepted_records
            and any(facet.terms for facet in self.query.facets)
        )

    def windows_by_id(self, deadline: float | None) -> dict[str, SourceWindow]:
        return {
            window.window_id: window
            for window in within_compilation_deadline(
                self.index.inventory.windows, deadline
            )
        }

    def identifier_windows(
        self,
        facets: tuple[QueryFacet, ...],
        prepared: set[str],
        deadline: float | None = None,
    ) -> tuple[str, ...]:
        identifiers = self.query.identifiers_for_facets(facets)
        return tuple(
            item.window_id
            for item in identifier_candidates(self.index, identifiers, deadline)
            if item.window_id in prepared
        )


@dataclass(frozen=True)
class RoleFusion:
    role: RoleRetrieval
    pool: tuple[ScoredWindow, ...]
    facets: tuple[QueryFacet, ...]
    identity: NumericalIdentity
    environment: NumericalEnvironment
    limits: tuple[SelectionLimit, ...]


def build_dense_request(
    roles: tuple[RoleRetrieval, ...],
    identity: NumericalIdentity,
    max_input_bytes: int = 256 * 1024**2,
    deadline: float | None = None,
) -> DenseRequest:
    size = _account_input(1024, identity, max_input_bytes)
    windows: dict[str, ScoringText] = {}
    facets: dict[str, ScoringText] = {}
    for role in within_compilation_deadline(roles, deadline):
        if not role.eligible:
            continue
        for window in within_compilation_deadline(
            role.index.inventory.windows, deadline
        ):
            if window.window_id not in windows:
                item = ScoringText(input_id=window.window_id, text=window.text)
                size = _account_input(size, item, max_input_bytes)
                windows[window.window_id] = item
        for facet in role.query.facets:
            if facet.facet_id not in facets:
                item = ScoringText(input_id=facet.facet_id, text=facet.text)
                size = _account_input(size, item, max_input_bytes)
                facets[facet.facet_id] = item
    return DenseRequest(
        identity=identity,
        windows=tuple(windows.values()),
        facets=tuple(facets.values()),
    )


def fuse_roles(
    roles: tuple[RoleRetrieval, ...],
    request: DenseRequest,
    result: DenseResult,
    deadline: float | None = None,
) -> tuple[RoleFusion, ...]:
    if deadline is not None:
        remaining_compilation_time(deadline)
    result.validate_request(request, deadline)
    if request != build_dense_request(roles, request.identity, deadline=deadline):
        raise ValueError("Dense request does not bind these captured roles.")
    return tuple(
        _fuse_role(role, result, deadline)
        for role in within_compilation_deadline(roles, deadline)
        if role.eligible
    )


def _query_limits(role: RoleRetrieval) -> list[SelectionLimit]:
    warnings = dict.fromkeys(
        (item.source, item.reason) for item in role.query.exclusions
    )
    return [
        SelectionLimit(kind="query", reason=reason, identities=(source,))
        for source, reason in warnings
    ]


def _fuse_role(
    role: RoleRetrieval, result: DenseResult, deadline: float | None
) -> RoleFusion:
    rankings = {item.facet_id: item.candidates for item in result.rankings}
    facets = tuple(facet for facet in role.query.facets if facet.facet_id in rankings)
    prepared = set(result.prepared_windows)
    limits = _query_limits(role)
    windows = role.windows_by_id(deadline)
    omitted = tuple(
        EncoderWindowOmission(
            **item.model_dump(),
            window=windows[item.input_id],
            input_digest=digest_payload(
                ScoringText(
                    input_id=item.input_id, text=windows[item.input_id].text
                ).model_dump(mode="json")
            ),
        )
        for item in within_compilation_deadline(result.window_omissions, deadline)
        if item.input_id in windows
    )
    facets_by_id = {facet.facet_id: facet for facet in role.query.facets}
    facet_omissions = tuple(
        EncoderFacetOmission(
            **item.model_dump(),
            facet_id=item.input_id,
            input_digest=digest_payload(
                ScoringText(
                    input_id=item.input_id, text=facets_by_id[item.input_id].text
                ).model_dump(mode="json")
            ),
        )
        for item in within_compilation_deadline(result.facet_omissions, deadline)
        if item.input_id in facets_by_id
    )
    if omitted or facet_omissions:
        limits.append(
            SelectionLimit(
                kind="tokenizer",
                reason="Encoder input exceeds token limit; complete input omitted.",
                identities=tuple(
                    item.input_id for item in (*omitted, *facet_omissions)
                ),
                token_omissions=(*omitted, *facet_omissions),
            )
        )
    lists: list[tuple[str, ...]] = []
    reserved: set[str] = set()
    for facet in facets:
        lexical = lexical_candidates(role.index, facet.terms, deadline)
        dense = rankings[facet.facet_id]
        for candidates, bound in ((lexical, LEXICAL_LIMIT), (dense, DENSE_LIMIT)):
            ids = tuple(
                item.window_id
                for item in candidates
                if item.window_id in prepared and item.window_id in windows
            )
            lists.append(ids)
            reserved.update(ids[:RESERVED_PER_LIST])
            if len(candidates) == bound:
                limits.append(
                    SelectionLimit(
                        kind="candidate",
                        reason="Candidate list reached its bound; unseen relevance is unknown.",
                        identities=(facet.facet_id,),
                    )
                )
    identifiers = role.identifier_windows(facets, prepared, deadline)
    if len(identifiers) == IDENTIFIER_LIMIT:
        limits.append(
            SelectionLimit(
                kind="candidate",
                reason="Identifier candidate list reached its bound; unseen relevance is unknown.",
            )
        )
    lists.append(identifiers)
    reserved.update(identifiers)
    scores: dict[str, float] = {}
    for ids in lists:
        for rank, identity in enumerate(ids, start=1):
            scores[identity] = scores.get(identity, 0.0) + 1 / (RRF_CONSTANT + rank)
    ordered = sorted(scores, key=lambda identity: (-scores[identity], identity))
    admitted = set(reserved)
    for identity in ordered:
        if len(admitted) >= POOL_LIMIT:
            break
        admitted.add(identity)
    if len(ordered) > POOL_LIMIT:
        limits.append(
            SelectionLimit(
                kind="candidate",
                reason="Fused pool reached its bound; omitted candidates were not reranked.",
                identities=tuple(
                    identity for identity in ordered if identity not in admitted
                ),
            )
        )
    pool = tuple(
        ScoredWindow(window_id=identity, score=scores[identity])
        for identity in ordered
        if identity in admitted
    )
    return RoleFusion(
        role, pool, facets, result.identity, result.environment, tuple(limits)
    )


def build_rerank_request(
    fusions: tuple[RoleFusion, ...],
    identity: NumericalIdentity,
    max_input_bytes: int = 256 * 1024**2,
    deadline: float | None = None,
) -> RerankRequest:
    size = _account_input(1024, identity, max_input_bytes)
    pairs = []
    for fusion in within_compilation_deadline(fusions, deadline):
        if fusion.identity != identity:
            raise ValueError("Reranker identity differs from dense identity.")
        windows = fusion.role.windows_by_id(deadline)
        revisions = dict(fusion.role.index.inventory.revisions)
        for facet in fusion.facets:
            for candidate in within_compilation_deadline(fusion.pool, deadline):
                window = windows[candidate.window_id]
                revision = revisions[window.record_id]
                passage = "Accepted lesson:\n" + revision.body
                passage += "\nQualifications:\n" + "\n".join(revision.qualifications)
                if window.kind == "evidence":
                    evidence = next(
                        item
                        for item in revision.evidence
                        if item.evidence_id == window.field_id
                    )
                    passage += "\nEvidence qualifications:\n" + "\n".join(
                        evidence.qualifications
                    )
                passage += SOURCE_WINDOW_PREFIX + window.text
                pair = RerankPair(
                    pair_id=digest_payload(
                        (fusion.role.role_id, facet.facet_id, window.window_id)
                    ),
                    role_id=fusion.role.role_id,
                    facet_id=facet.facet_id,
                    window_id=window.window_id,
                    query=facet.text,
                    passage=passage,
                )
                size = _account_input(size, pair, max_input_bytes)
                pairs.append(pair)
    return RerankRequest(identity=identity, pairs=tuple(pairs))


def select_role(
    fusion: RoleFusion, request: RerankRequest, result: RerankResult
) -> MemorySelection:
    result.validate_request(request)
    return select_reranked_roles((fusion,), request, result)[fusion.role.role_id]


def select_reranked_roles(
    fusions: tuple[RoleFusion, ...],
    request: RerankRequest,
    result: RerankResult,
    deadline: float | None = None,
) -> dict[str, MemorySelection]:
    """Select from a batch whose worker result has been validated against its request."""
    pairs_by_role: dict[str, list[RerankPair]] = defaultdict(list)
    for pair in within_compilation_deadline(request.pairs, deadline):
        pairs_by_role[pair.role_id].append(pair)
    scores = {
        item.pair_id: item.score
        for item in within_compilation_deadline(result.scores, deadline)
    }
    omissions_by_role: dict[str, list[TokenOmission]] = defaultdict(list)
    if result.omissions:
        role_ids = {
            pair.pair_id: pair.role_id
            for pair in within_compilation_deadline(request.pairs, deadline)
        }
        for item in within_compilation_deadline(result.omissions, deadline):
            omissions_by_role[role_ids[item.input_id]].append(item)
    selections = {}
    for fusion in within_compilation_deadline(fusions, deadline):
        if (
            result.identity != fusion.identity
            or result.environment != fusion.environment
        ):
            raise ValueError("Numerical identity/environment changed between phases.")
        role_id = fusion.role.role_id
        selections[role_id] = _select_reranked_role(
            fusion,
            tuple(pairs_by_role[role_id]),
            scores,
            omissions_by_role[role_id],
            deadline,
        )
    return selections


def _select_reranked_role(
    fusion: RoleFusion,
    actual: tuple[RerankPair, ...],
    scores: dict[str, float],
    token_omissions: list[TokenOmission],
    deadline: float | None,
) -> MemorySelection:
    if (
        build_rerank_request((fusion,), fusion.identity, deadline=deadline).pairs
        != actual
    ):
        raise ValueError("Rerank request does not bind the captured role and pool.")
    bundles = _admitted_bundles(fusion, actual, scores, deadline)
    limits = list(fusion.limits)
    if token_omissions:
        omissions = _reranker_omissions(fusion, actual, token_omissions, deadline)
        limits.append(
            SelectionLimit(
                kind="tokenizer",
                reason="Reranker pair and complete conditions exceed token limit; pair omitted.",
                identities=omitted_input_ids(omissions),
                token_omissions=omissions,
            )
        )
    selected = _pack(fusion.role, bundles, limits, deadline)
    return _selection(fusion.role, selected, tuple(limits), fusion)


def _reranker_omissions(
    fusion: RoleFusion,
    pairs: tuple[RerankPair, ...],
    observations: list[TokenOmission],
    deadline: float | None,
) -> tuple[RerankerOmission, ...]:
    by_id = {pair.pair_id: pair for pair in pairs}
    windows = fusion.role.windows_by_id(deadline)
    grouped: dict[str, list[OmittedRerankerPair]] = defaultdict(list)
    for item in within_compilation_deadline(observations, deadline):
        pair = by_id[item.input_id]
        grouped[pair.window_id].append(
            OmittedRerankerPair(
                **item.model_dump(),
                facet_id=pair.facet_id,
                input_digest=digest_payload(pair.model_dump(mode="json")),
            )
        )
    return tuple(
        RerankerOmission(
            node_id=fusion.role.node_id,
            window=windows[window_id],
            passage=by_id[omissions[0].input_id].passage,
            pairs=tuple(omissions),
        )
        for window_id, omissions in grouped.items()
    )


def _admitted_bundles(
    fusion: RoleFusion,
    pairs: tuple[RerankPair, ...],
    scores: dict[str, float],
    deadline: float | None,
) -> tuple[SelectedMemory, ...]:
    windows = fusion.role.windows_by_id(deadline)
    facets = {facet.facet_id: facet for facet in fusion.facets}
    support: dict[str, list[FacetSupport]] = {}
    for pair in within_compilation_deadline(pairs, deadline):
        score = scores.get(pair.pair_id)
        if score is None or score < fusion.identity.admission_threshold:
            continue
        window = windows[pair.window_id]
        terms = facets[pair.facet_id].terms
        support.setdefault(pair.window_id, []).append(
            FacetSupport(
                facet_id=pair.facet_id,
                rerank_score=score,
                lexical_evidence=frozen_bm25(fusion.role.index, window, terms),
                lexical_score=fusion.role.index.score_window(window, terms),
            )
        )
    bundles: dict[str, list[AdmittedWindow]] = {}
    for candidate in fusion.pool:
        if candidate.window_id in support:
            window = windows[candidate.window_id]
            bundles.setdefault(window.record_id, []).append(
                AdmittedWindow(
                    window=window,
                    fusion_score=candidate.score,
                    support=tuple(support[candidate.window_id]),
                )
            )
    revisions = dict(fusion.role.index.inventory.revisions)
    return tuple(
        SelectedMemory(
            record_id=identity,
            revision=revisions[identity],
            windows=tuple(sorted(entries, key=lambda entry: entry.window.window_id)),
        )
        for identity, entries in bundles.items()
    )


def _pack(
    role: RoleRetrieval,
    bundles: tuple[SelectedMemory, ...],
    limits: list[SelectionLimit],
    deadline: float | None,
) -> tuple[SelectedMemory, ...]:
    remaining = list(bundles)
    selected: list[SelectedMemory] = []
    covered: set[str] = set()
    while remaining:
        item = min(
            within_compilation_deadline(remaining, deadline),
            key=lambda candidate: bundle_order(candidate, covered),
        )
        remaining.remove(item)
        if len(selected) == role.max_records:
            limits.append(
                SelectionLimit(
                    kind="record",
                    reason="Complete bundle omitted by record limit.",
                    identities=(item.record_id,),
                )
            )
        elif len(render_selection((*selected, item))) > role.max_chars:
            limits.append(
                SelectionLimit(
                    kind="characters",
                    reason="Complete bundle does not fit character limit.",
                    identities=(item.record_id,),
                )
            )
        else:
            selected.append(item)
            covered.update(facet_ids(item))
    if not selected:
        limits.append(
            SelectionLimit(
                kind="empty",
                reason="No admitted complete bundle fits delivery limits."
                if bundles
                else "No window passed prepared relevance admission.",
            )
        )
    return tuple(selected)


def empty_selection(role: RoleRetrieval) -> MemorySelection:
    if role.eligible:
        raise ValueError(
            "Eligible memory requires numerical scoring, not lexical fallback."
        )
    reason = (
        "Valid snapshot contains no eligible accepted records."
        if not role.corpus.has_accepted_records
        else "Insufficient eligible frozen query context."
    )
    return _selection(
        role, (), (*_query_limits(role), SelectionLimit(kind="empty", reason=reason))
    )


def selection_without_rerank(fusion: RoleFusion) -> MemorySelection:
    if fusion.pool and fusion.facets:
        raise ValueError("Nonempty fused pairs require the prepared reranker.")
    return _selection(
        fusion.role,
        (),
        (
            *fusion.limits,
            SelectionLimit(
                kind="empty", reason="No usable numerical facet/window pairs remain."
            ),
        ),
        fusion,
    )


def _selection(
    role: RoleRetrieval,
    selected: tuple[SelectedMemory, ...],
    limits: tuple[SelectionLimit, ...],
    fusion: RoleFusion | None = None,
) -> MemorySelection:
    rendered = render_selection(selected)
    return MemorySelection(
        node_id=role.node_id,
        role=role.role,
        query=role.query,
        max_records=role.max_records,
        max_chars=role.max_chars,
        append_after_fragment_count=role.append_after_fragment_count,
        selected=selected,
        rendered=rendered,
        rendered_chars=len(rendered),
        limits=limits,
        numerical_identity=fusion.identity if fusion else None,
        numerical_environment=fusion.environment if fusion else None,
        scored_corpus_digest=role.corpus.accepted_digest if fusion else None,
        statistics=selected_statistics(role.corpus, selected),
    )


def _account_input(current: int, item: FrozenModel, limit: int) -> int:
    size = (
        current
        + len(
            json.dumps(item.model_dump(mode="json"), ensure_ascii=True).encode("utf-8")
        )
        + 2
    )
    if size > limit:
        raise ValueError(
            "Numerical request exceeds the whole-compilation working-memory allowance; coverage was not reduced."
        )
    return size

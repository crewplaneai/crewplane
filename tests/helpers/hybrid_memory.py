"""Deterministic numerical fixtures for the real hybrid core, never production."""

from crewplane.core.memory.query import QueryContribution, build_query
from crewplane.core.memory.scoring import (
    DenseRanking,
    DenseResult,
    NumericalDiagnostics,
    NumericalEnvironment,
    NumericalIdentity,
    PairScore,
    RerankResult,
    ScoredCandidate,
)
from tests.experiments.memory.record_reference.lexical import RetrievalCorpus
from tests.experiments.memory.record_reference.models import MemorySnapshot
from tests.experiments.memory.record_reference.retrieval import (
    RoleRetrieval,
    build_dense_request,
    build_rerank_request,
    empty_selection,
    fuse_roles,
    select_role,
)

IDENTITY = NumericalIdentity(
    encoder_revision="fixture-encoder",
    reranker_revision="fixture-reranker",
    assets_digest="a" * 64,
    tokenizer_digest="b" * 64,
    onnxruntime_version="fixture",
    numpy_version="fixture",
    tokenizers_version="fixture",
    onnx_version="fixture",
    admission_threshold=0.5,
)
ENVIRONMENT = NumericalEnvironment(
    python="fixture",
    onnxruntime="fixture",
    numpy="fixture",
    tokenizers="fixture",
    onnx="fixture",
    machine="fixture",
    processor="fixture",
)
DIAGNOSTICS = NumericalDiagnostics(
    startup_seconds=0,
    corpus_seconds=0,
    query_seconds=0,
    rerank_seconds=0,
    elapsed_seconds=0,
    peak_memory_bytes=0,
)


def role_for(
    snapshot: MemorySnapshot, text: str, max_records: int = 5, max_chars: int = 8000
) -> RoleRetrieval:
    return RoleRetrieval(
        RetrievalCorpus(snapshot),
        "work",
        "executor",
        build_query((QueryContribution(kind="literal", source="task", text=text),)),
        max_records,
        max_chars,
    )


def dense_result(request):
    ids = sorted(item.input_id for item in request.windows)
    return DenseResult(
        input_digest=request.input_digest,
        identity=request.identity,
        environment=ENVIRONMENT,
        prepared_windows=tuple(ids),
        rankings=tuple(
            DenseRanking(
                facet_id=facet.input_id,
                candidates=tuple(
                    ScoredCandidate(window_id=identity, score=0.25)
                    for identity in ids[:64]
                ),
            )
            for facet in request.facets
        ),
        diagnostics=DIAGNOSTICS,
    )


def fusion_for(role):
    request = build_dense_request((role,), IDENTITY)
    return fuse_roles((role,), request, dense_result(request))[0]


def rerank_result(request, scores=None):
    return RerankResult(
        input_digest=request.input_digest,
        identity=request.identity,
        environment=ENVIRONMENT,
        scores=tuple(
            PairScore(
                pair_id=pair.pair_id,
                score=scores.get(pair.window_id, -1.0) if scores is not None else 1.0,
            )
            for pair in request.pairs
        ),
        diagnostics=DIAGNOSTICS,
    )


def select_fixture(role, scores=None):
    if not role.eligible:
        return empty_selection(role)
    fusion = fusion_for(role)
    request = build_rerank_request((fusion,), IDENTITY)
    return select_role(fusion, request, rerank_result(request, scores))


def lexical_dense_result(request):
    import base64
    import struct

    from crewplane.core.memory.models import digest_payload
    from crewplane.core.memory.query import tokens
    from crewplane.core.memory.scoring import SectionVector

    windows = {item.input_id: set(tokens(item.text)[0]) for item in request.windows}
    windows.update({item.input_id: set() for item in request.reuse})
    rankings = []
    for facet in request.facets:
        terms = set(tokens(facet.text)[0])
        scores = tuple(
            ScoredCandidate(
                window_id=identity,
                score=len(terms & found) / max(1, len(terms | found)),
            )
            for identity, found in windows.items()
        )
        rankings.append(
            DenseRanking(
                facet_id=facet.input_id,
                candidates=tuple(
                    sorted(scores, key=lambda item: (-item.score, item.window_id))[:64]
                ),
            )
        )
    return DenseResult(
        input_digest=request.input_digest,
        identity=request.identity,
        environment=ENVIRONMENT,
        prepared_windows=tuple(windows),
        encoded=tuple(
            SectionVector(
                input_id=item.input_id,
                model=digest_payload(request.identity.model_dump()),
                data=base64.b64encode(struct.pack("<1024f", 1, *([0] * 1023))).decode(),
            )
            for item in request.windows
        )
        if request.return_vectors
        else (),
        rankings=tuple(rankings),
        diagnostics=DIAGNOSTICS,
    )


def lexical_rerank_result(request):
    from crewplane.core.memory.query import tokens

    return RerankResult(
        input_digest=request.input_digest,
        identity=request.identity,
        environment=ENVIRONMENT,
        scores=tuple(
            PairScore(
                pair_id=pair.pair_id,
                score=1.0
                if set(tokens(pair.query)[0]) & set(tokens(pair.passage)[0])
                else -1.0,
            )
            for pair in request.pairs
        ),
        diagnostics=DIAGNOSTICS,
    )


def enable_numerical_evaluation(monkeypatch):
    from functools import partial

    from crewplane.cli.memory import preflight

    evaluate = partial(preflight.score_roles, evaluate_numerical=True)
    monkeypatch.setattr(preflight, "score_roles", evaluate)


def install_cli_fixture(monkeypatch, evaluate_numerical=True):
    from contextlib import nullcontext

    from crewplane.artifacts.memory.scoring_assets import AssetManifest, PreparedAssets
    from crewplane.cli.memory import preflight

    def prepared(root, deadline):
        del deadline
        manifest = AssetManifest.model_construct(identity=IDENTITY, files=())
        return nullcontext(PreparedAssets(IDENTITY, root, manifest))

    async def dense(request, assets, remaining_seconds):
        del assets, remaining_seconds
        return lexical_dense_result(request)

    async def rerank(request, assets, remaining_seconds):
        del assets, remaining_seconds
        return lexical_rerank_result(request)

    if evaluate_numerical:
        enable_numerical_evaluation(monkeypatch)
    monkeypatch.setattr(preflight, "use_prepared_assets", prepared)
    monkeypatch.setattr(preflight, "score_dense", dense)
    monkeypatch.setattr(preflight, "score_rerank", rerank)

from dataclasses import replace

import pytest

from crewplane.core.memory.scoring import ScoredCandidate, TokenOmission
from tests.experiments.memory.record_reference.candidates import LessonProposal
from tests.experiments.memory.record_reference.fixtures import accepted_snapshot
from tests.experiments.memory.record_reference.models import MemorySnapshot
from tests.experiments.memory.record_reference.retrieval import (
    build_dense_request,
    build_rerank_request,
    empty_selection,
    fuse_roles,
    select_reranked_roles,
    select_role,
    selection_without_rerank,
)
from tests.helpers.hybrid_memory import (
    IDENTITY,
    dense_result,
    fusion_for,
    rerank_result,
    role_for,
)


def test_reserved_lists_survive_bounded_fusion_and_pairs():
    snapshot = MemorySnapshot(
        records=tuple(
            accepted_snapshot(
                LessonProposal(
                    title=f"Title {i}",
                    body=f"{('alpha', 'beta', 'gamma', 'delta')[i // 80]} src/key{i}.py",
                )
            ).records[0]
            for i in range(320)
        )
    )
    role = role_for(snapshot, "alpha. beta. gamma. delta.")
    fusion = fusion_for(role)
    assert len(fusion.pool) == 128
    assert len({item.window_id for item in fusion.pool}) == len(fusion.pool)
    request = build_dense_request((role,), IDENTITY)
    dense = dense_result(request)
    pool = {item.window_id for item in fusion.pool}
    assert set(item.window_id for item in dense.rankings[0].candidates[:8]) <= pool
    from tests.experiments.memory.record_reference.lexical import lexical_candidates

    for facet in role.query.facets:
        assert {
            item.window_id for item in lexical_candidates(role.index, facet.terms)[:8]
        } <= pool
    pairs = build_rerank_request((fusion,), IDENTITY).pairs
    assert len(pairs) == len(fusion.facets) * len(fusion.pool) == 512
    assert fusion == fuse_roles((role,), request, dense)[0]


def test_multiple_roles_share_dense_content_but_pairs_remain_role_bound():
    role = role_for(
        accepted_snapshot(
            LessonProposal(
                title="Retry",
                body="Retry only once",
                qualifications=("Never retry a commit",),
            )
        ),
        "retry",
    )
    reviewer = replace(role, role="reviewer")
    request = build_dense_request((role, reviewer), IDENTITY)
    assert len(request.windows) == len(role.index.inventory.windows)
    assert len(request.facets) == len(role.query.facets)
    fusions = fuse_roles((role, reviewer), request, dense_result(request))
    rerank = build_rerank_request(fusions, IDENTITY)
    pairs = rerank.pairs
    assert len({pair.pair_id for pair in pairs}) == len(pairs)
    assert all(
        "Retry only once" in pair.passage and "Never retry a commit" in pair.passage
        for pair in pairs
    )
    omissions = tuple(
        TokenOmission(input_id=pair.pair_id, observed_tokens=9000)
        for pair in reversed(pairs)
    )
    result = rerank_result(rerank).model_copy(
        update={"scores": (), "omissions": omissions}
    )
    result.validate_request(rerank)
    selections = select_reranked_roles(fusions, rerank, result)
    for owner in (role, reviewer):
        limit = next(
            item
            for item in selections[owner.role_id].limits
            if item.kind == "tokenizer"
        )
        assert limit.identities == tuple(
            pair.pair_id for pair in reversed(pairs) if pair.role_id == owner.role_id
        )


def test_no_eligible_context_requires_no_numerical_identity():
    role = role_for(MemorySnapshot(), "task")
    selected = empty_selection(role)
    assert selected.numerical_identity is None and selected.statistics is None
    role = role_for(
        accepted_snapshot(LessonProposal(title="Retry", body="Retry")), "the and"
    )
    assert not empty_selection(role).rendered
    with pytest.raises(ValueError, match="requires numerical"):
        empty_selection(replace(role, query=role_for(MemorySnapshot(), "retry").query))


def test_query_term_limit_keeps_separate_source_ranges_and_one_warning():
    admitted, first, second = (
        " ".join(f"v{i:04d}" for i in indices)
        for indices in (range(256), range(256, 2500), range(2500, 5000))
    )
    text = f"{admitted} {first} v0000 {second}"
    selection = empty_selection(role_for(MemorySnapshot(), text))

    assert [text[item.start : item.end] for item in selection.query.exclusions] == [
        first,
        second,
    ]
    assert [
        (limit.reason, limit.identities)
        for limit in selection.limits
        if limit.kind == "query"
    ] == [("query lexical term limit", ("task",))]


def test_omitted_dense_facet_cannot_fall_back_to_lexical():
    role = role_for(
        accepted_snapshot(LessonProposal(title="Retry", body="Retry")), "retry"
    )
    request = build_dense_request((role,), IDENTITY)
    result = dense_result(request).model_copy(
        update={
            "rankings": (),
            "facet_omissions": (
                TokenOmission(
                    input_id=request.facets[0].input_id, observed_tokens=8193
                ),
            ),
        }
    )
    fusion = fuse_roles((role,), request, result)[0]
    assert not fusion.pool and not build_rerank_request((fusion,), IDENTITY).pairs
    selection = selection_without_rerank(fusion)
    assert not selection.rendered
    limit = next(limit for limit in selection.limits if limit.kind == "tokenizer")
    assert (
        tuple(
            TokenOmission.model_validate(
                item.model_dump(include={"input_id", "observed_tokens", "limit"})
            )
            for item in limit.token_omissions
        )
        == result.facet_omissions
    )
    assert limit.token_omissions[0].observed_tokens == 8193


def test_identifier_in_omitted_facet_cannot_reserve_a_rerank_candidate():
    snapshot = MemorySnapshot(
        records=tuple(
            accepted_snapshot(
                LessonProposal(title=f"Rule {i}", body=f"rules/{i}.py")
            ).records[0]
            for i in range(33)
        )
    )
    role = role_for(snapshot, "rules/0.py. Parking.")
    request = build_dense_request((role,), IDENTITY)
    omitted, retained = request.facets
    target = next(
        window.input_id for window in request.windows if window.text == "rules/0.py"
    )
    candidates = tuple(
        ScoredCandidate(window_id=identity, score=0.25)
        for identity in sorted(
            w.input_id for w in request.windows if w.input_id != target
        )[:64]
    )
    dense = dense_result(request)
    result = dense.model_copy(
        update={
            "rankings": (
                dense.rankings[1].model_copy(update={"candidates": candidates}),
            ),
            "facet_omissions": (
                TokenOmission(input_id=omitted.input_id, observed_tokens=8193),
            ),
        }
    )

    fusion = fuse_roles((role,), request, result)
    pairs = build_rerank_request(fusion, IDENTITY).pairs
    assert {pair.facet_id for pair in pairs} == {retained.input_id}
    assert {pair.window_id for pair in pairs} == {item.window_id for item in candidates}


def test_wrong_role_bound_request_and_result_are_rejected():
    role = role_for(
        accepted_snapshot(LessonProposal(title="Retry", body="Retry")), "retry"
    )
    fusion = fusion_for(role)
    request = build_rerank_request((fusion,), IDENTITY)
    result = rerank_result(request)
    with pytest.raises(ValueError, match="binding mismatch"):
        select_role(
            fusion, request, result.model_copy(update={"input_digest": "0" * 64})
        )
    changed = request.model_copy(
        update={
            "pairs": tuple(
                pair.model_copy(update={"passage": "stripped conditions"})
                for pair in request.pairs
            )
        }
    )
    with pytest.raises(ValueError, match="captured role"):
        select_role(fusion, changed, rerank_result(changed))


def test_compilation_request_memory_bound_covers_all_roles():
    role = role_for(
        accepted_snapshot(LessonProposal(title="Retry", body="Retry once")), "retry"
    )
    with pytest.raises(ValueError, match="whole-compilation working-memory"):
        build_dense_request((role,), IDENTITY, 1)
    fusions = (fusion_for(role),)
    with pytest.raises(ValueError, match="whole-compilation working-memory"):
        build_rerank_request(fusions, IDENTITY, 1)


def test_reranker_omission_observation_survives_frozen_selection():
    from tests.experiments.memory.record_reference.selection import (
        MemorySelection,
        SelectionLimit,
    )

    role = role_for(
        accepted_snapshot(LessonProposal(title="Retry", body="Retry")),
        "Retry once. Inspect conditions.",
    )
    fusion = fusion_for(role)
    request = build_rerank_request((fusion,), IDENTITY)
    result = rerank_result(request).model_copy(
        update={
            "scores": (),
            "omissions": tuple(
                TokenOmission(input_id=pair.pair_id, observed_tokens=9000)
                for pair in request.pairs
            ),
        }
    )
    selection = select_role(fusion, request, result)
    frozen = MemorySelection.model_validate_json(selection.model_dump_json())
    limit = next(item for item in frozen.limits if item.kind == "tokenizer")
    assert len(limit.token_omissions) == len({pair.window_id for pair in request.pairs})
    observations = {}
    for window in limit.token_omissions:
        assert window.phase == "reranker-pair"
        assert len(window.pairs) == 2
        for pair in window.pairs:
            observations[pair.input_id] = pair.observed_tokens
    assert observations == {
        item.input_id: item.observed_tokens for item in result.omissions
    }
    assert not frozen.rendered
    with pytest.raises(ValueError, match="bound token"):
        SelectionLimit(kind="tokenizer", reason="missing counts", identities=("x",))
    with pytest.raises(ValueError, match="only to tokenizer"):
        SelectionLimit(
            kind="empty", reason="wrong kind", token_omissions=limit.token_omissions
        )

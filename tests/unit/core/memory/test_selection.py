import pytest
from pydantic import ValidationError

from crewplane.core.memory.policy import MAX_QUERY_TERMS
from tests.experiments.memory.record_reference.candidates import LessonProposal
from tests.experiments.memory.record_reference.fixtures import accepted_snapshot
from tests.experiments.memory.record_reference.models import MemorySnapshot
from tests.experiments.memory.record_reference.retrieval import (
    MemorySelection,
    empty_selection,
)
from tests.helpers.hybrid_memory import role_for, select_fixture


def selection():
    return select_fixture(
        role_for(
            accepted_snapshot(
                LessonProposal(
                    title="Retry",
                    body="Retry once",
                    qualifications=("Never unsafe operations",),
                )
            ),
            "retry",
        )
    )


def test_frozen_roundtrip_needs_neither_store_nor_models():
    selected = selection()
    assert MemorySelection.model_validate_json(selected.model_dump_json()) == selected


@pytest.mark.parametrize(
    "tamper",
    [
        "rendered",
        "rendered_chars",
        "max_chars",
        "policy",
        "terms",
        "examined_chars",
        "digest",
        "role",
        "range",
        "score",
        "field_length",
        "bm25",
    ],
)
def test_frozen_contract_rejects_tampering(tamper):
    payload = selection().model_dump(mode="json")
    if tamper == "rendered":
        payload["rendered"] += "injected"
    elif tamper == "rendered_chars":
        payload["rendered_chars"] += 1
    elif tamper == "max_chars":
        payload["max_chars"] = 1
    elif tamper == "policy":
        payload["retrieval_revision"] = 999
    elif tamper == "terms":
        payload["query"]["terms"] = ["other"]
    elif tamper == "examined_chars":
        payload["query"]["examined_chars"] = 0
    elif tamper == "digest":
        payload["selected"][0]["revision"]["content_digest"] = "0" * 64
    elif tamper == "role":
        payload["role"] = "system"
    elif tamper == "range":
        payload["selected"][0]["windows"][0]["window"]["start"] += 1
    elif tamper == "score":
        payload["selected"][0]["windows"][0]["support"][0]["rerank_score"] = -1
    elif tamper == "field_length":
        field = payload["statistics"]["lengths"][0]
        field["length"] += 1
        average = next(
            row
            for row in payload["statistics"]["averages"]
            if row["kind"] == field["kind"]
        )
        average["length"] = field["length"]
    else:
        payload["selected"][0]["windows"][0]["support"][0]["lexical_score"] += 1
    with pytest.raises(ValidationError):
        MemorySelection.model_validate(payload)


def test_frozen_query_rejects_tampered_lexical_omission_range():
    text = " ".join(f"term{index}" for index in range(MAX_QUERY_TERMS + 1))
    selected = empty_selection(role_for(MemorySnapshot(), text))
    payload = selected.model_dump(mode="json")
    assert MemorySelection.model_validate(payload) == selected

    (omission,) = payload["query"]["exclusions"]
    omission["end"] -= 1
    with pytest.raises(ValidationError, match="frozen eligible contributions"):
        MemorySelection.model_validate(payload)


def test_diagnostic_changes_do_not_change_semantic_identity():
    selected = selection()
    changed = selected.model_copy(
        update={
            "limits": (),
            "query": selected.query.model_copy(update={"examined_chars": 0}),
        }
    )
    assert changed.semantic_payload() == selected.semantic_payload()


def all_omitted_selection(phase):
    from crewplane.core.memory.scoring import TokenOmission
    from tests.experiments.memory.record_reference.retrieval import (
        build_dense_request,
        build_rerank_request,
        fuse_roles,
        select_role,
        selection_without_rerank,
    )
    from tests.helpers.hybrid_memory import IDENTITY, dense_result, rerank_result

    role = role_for(
        accepted_snapshot(
            LessonProposal(
                title="Retry", body="Retry once", qualifications=("Never unsafe",)
            )
        ),
        "retry",
    )
    request = build_dense_request((role,), IDENTITY)
    dense = dense_result(request)
    if phase == "encoder-window":
        dense = dense.model_copy(
            update={
                "prepared_windows": (),
                "rankings": tuple(
                    item.model_copy(update={"candidates": ()})
                    for item in dense.rankings
                ),
                "window_omissions": tuple(
                    TokenOmission(input_id=item.input_id, observed_tokens=9000)
                    for item in request.windows
                ),
            }
        )
    elif phase == "encoder-facet":
        dense = dense.model_copy(
            update={
                "rankings": (),
                "facet_omissions": tuple(
                    TokenOmission(input_id=item.input_id, observed_tokens=9000)
                    for item in request.facets
                ),
            }
        )
    fusion = fuse_roles((role,), request, dense)[0]
    if phase != "reranker-pair":
        return selection_without_rerank(fusion), role
    rerank = build_rerank_request((fusion,), IDENTITY)
    result = rerank_result(rerank).model_copy(
        update={
            "scores": (),
            "omissions": tuple(
                TokenOmission(input_id=pair.pair_id, observed_tokens=9000)
                for pair in rerank.pairs
            ),
        }
    )
    return select_role(fusion, rerank, result), role


@pytest.mark.parametrize("phase", ["encoder-window", "encoder-facet", "reranker-pair"])
def test_all_omitted_inputs_have_resolvable_frozen_bindings(phase):
    from crewplane.core.memory.models import digest_payload
    from tests.experiments.memory.record_reference.retrieval import (
        build_dense_request,
        build_rerank_request,
    )
    from tests.helpers.hybrid_memory import IDENTITY, fusion_for

    selection, role = all_omitted_selection(phase)
    frozen = MemorySelection.model_validate_json(selection.model_dump_json())
    assert not frozen.selected and not frozen.rendered
    omissions = next(
        item.token_omissions for item in frozen.limits if item.kind == "tokenizer"
    )
    assert all(omission.phase == phase for omission in omissions)
    if phase == "reranker-pair":
        pairs = build_rerank_request((fusion_for(role),), IDENTITY).pairs
        inputs = {pair.pair_id: pair for pair in pairs}
        for group in omissions:
            assert group.window in role.index.inventory.windows
            assert "Retry once" in group.passage and "Never unsafe" in group.passage
            for observation in group.pairs:
                pair = inputs.pop(observation.input_id)
                assert (pair.window_id, pair.facet_id, pair.passage) == (
                    group.window.window_id,
                    observation.facet_id,
                    group.passage,
                )
                assert observation.observed_tokens == 9000
                assert observation.input_digest == digest_payload(
                    pair.model_dump(mode="json")
                )
        assert not inputs
    else:
        dense = build_dense_request((role,), IDENTITY)
        texts = dense.facets if phase == "encoder-facet" else dense.windows
        expected = {item.input_id: item for item in texts}
        for observation in omissions:
            item = expected.pop(observation.input_id)
            assert observation.observed_tokens == 9000
            if phase == "encoder-facet":
                assert observation.facet_id == item.input_id
            else:
                assert observation.window in role.index.inventory.windows
                assert observation.window.window_id == item.input_id
            assert observation.input_digest == digest_payload(
                item.model_dump(mode="json")
            )
        assert not expected
    assert (
        frozen.semantic_payload()
        == frozen.model_copy(update={"limits": ()}).semantic_payload()
    )


@pytest.mark.parametrize(
    ("phase", "tamper"),
    [
        (phase, tamper)
        for phase in ("encoder-window", "encoder-facet", "reranker-pair")
        for tamper in ("unknown-id", "input-digest")
    ]
    + [
        (phase, tamper)
        for phase in ("encoder-window", "reranker-pair")
        for tamper in ("source-range", "source-owner", "window-text")
    ]
    + [(phase, "facet") for phase in ("encoder-facet", "reranker-pair")]
    + [
        ("reranker-pair", "passage"),
        ("reranker-pair", "duplicate-window"),
        ("reranker-pair", "origin-node"),
        ("reranker-pair", "role"),
    ],
)
def test_all_omitted_frozen_bindings_reject_tampering(phase, tamper):
    selection, _ = all_omitted_selection(phase)
    payload = selection.model_dump(mode="json")
    limit = next(item for item in payload["limits"] if item["kind"] == "tokenizer")
    omission = limit["token_omissions"][0]
    observation = omission["pairs"][0] if phase == "reranker-pair" else omission
    if tamper == "unknown-id":
        limit["identities"][0] = observation["input_id"] = "unknown-input"
    elif tamper == "input-digest":
        observation["input_digest"] = "0" * 64
    elif tamper == "source-range":
        omission["window"]["start"] += 1
        omission["window"]["end"] += 1
    elif tamper == "window-text":
        omission["window"]["text"] = omission["window"]["text"].swapcase()
    elif tamper == "source-owner":
        omission["window"]["record_id"] = "another-owner"
    elif tamper == "facet":
        observation["facet_id"] = "unknown-facet"
    elif tamper == "duplicate-window":
        limit["token_omissions"].append(omission)
        limit["identities"].extend(pair["input_id"] for pair in omission["pairs"])
    elif tamper == "origin-node":
        omission["node_id"] = "another-source-node"
    elif tamper == "role":
        payload["role"] = "reviewer"
    else:
        omission["passage"] += "changed complete input"
    with pytest.raises(ValidationError):
        MemorySelection.model_validate(payload)


def test_omitted_pair_bindings_survive_foreach_delivery_ownership_remapping():
    selected, _ = all_omitted_selection("reranker-pair")
    inherited = selected.model_copy(update={"node_id": "generated-child"})
    frozen = MemorySelection.model_validate_json(inherited.model_dump_json())
    assert frozen.limits == selected.limits


@pytest.mark.parametrize("runtime", ["onnxruntime", "numpy", "tokenizers", "onnx"])
def test_frozen_selection_requires_pinned_runtime_versions(runtime):
    payload = selection().model_dump(mode="json")
    payload["numerical_environment"][runtime] = "different"
    with pytest.raises(ValueError, match="runtime identity"):
        MemorySelection.model_validate(payload)

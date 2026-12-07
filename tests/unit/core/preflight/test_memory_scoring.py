import pytest
from pydantic import ValidationError

from crewplane.core.memory.scoring import (
    DenseRequest,
    DenseResult,
    PairScore,
    RerankRequest,
    RerankResult,
    ScoredCandidate,
    ScoringText,
)
from tests.helpers.hybrid_memory import IDENTITY, dense_result, rerank_result


@pytest.mark.parametrize(
    "damage",
    ["digest", "model", "unknown", "missing", "duplicate", "dimension", "phase"],
)
def test_dense_result_is_bound_to_complete_host_request(damage):
    request = DenseRequest(
        identity=IDENTITY,
        windows=(ScoringText(input_id="window", text="evidence"),),
        facets=(ScoringText(input_id="facet", text="question"),),
    )
    payload = dense_result(request).model_dump(mode="json")
    if damage == "digest":
        payload["input_digest"] = "0" * 64
    elif damage == "model":
        payload["identity"]["encoder_revision"] = "wrong"
    elif damage == "unknown":
        payload["rankings"][0]["candidates"][0]["window_id"] = "unknown"
    elif damage == "missing":
        payload["rankings"] = []
    elif damage == "duplicate":
        payload["prepared_windows"].append("window")
    elif damage == "dimension":
        payload["dimensions"] = 12
    else:
        payload["phase"] = "rerank"
    with pytest.raises(ValueError):
        DenseResult.model_validate(payload).validate_request(request)


@pytest.mark.parametrize("score", [float("nan"), float("inf"), -float("inf")])
def test_numerical_values_must_be_finite(score):
    with pytest.raises(ValidationError):
        PairScore(pair_id="pair", score=score)
    with pytest.raises(ValidationError):
        ScoredCandidate(window_id="window", score=score)


def test_empty_required_result_partitions_are_exact():
    request = RerankRequest(identity=IDENTITY, pairs=())
    result = rerank_result(request)
    result.validate_request(request)
    tampered = result.model_dump(mode="json")
    tampered["scores"] = [{"pair_id": "invented", "score": 1.0}]
    with pytest.raises(ValueError, match="unknown"):
        RerankResult.model_validate(tampered).validate_request(request)


@pytest.mark.parametrize("runtime", ["onnxruntime", "numpy", "tokenizers", "onnx"])
def test_result_requires_all_pinned_runtime_versions(runtime):
    request = RerankRequest(identity=IDENTITY, pairs=())
    payload = rerank_result(request).model_dump(mode="json")
    payload["environment"][runtime] = "different"
    with pytest.raises(ValueError, match="runtime"):
        RerankResult.model_validate(payload).validate_request(request)


def test_legacy_runtime_identity_is_not_reinterpreted():
    from crewplane.core.memory.scoring import NumericalIdentity

    payload = IDENTITY.model_dump(mode="json")
    for field in (
        "onnxruntime_version",
        "numpy_version",
        "tokenizers_version",
        "onnx_version",
    ):
        payload.pop(field)
    payload.update(torch_version="old", transformers_version="old")
    with pytest.raises(ValidationError):
        NumericalIdentity.model_validate(payload)

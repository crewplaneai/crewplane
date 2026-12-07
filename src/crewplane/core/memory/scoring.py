"""Content-bound numerical DTOs. Core never loads a model or runs a process."""

import base64
import math
import struct
from typing import Literal, Self

from pydantic import Field, FiniteFloat, model_validator

from crewplane.core.memory.models import Digest, FrozenModel, digest_payload
from crewplane.core.memory.policy import (
    DENSE_LIMIT,
    PAIR_LIMIT,
    within_compilation_deadline,
)

SOURCE_WINDOW_PREFIX = "\nSource window:\n"


class NumericalIdentity(FrozenModel):
    encoder_revision: str = Field(min_length=1)
    reranker_revision: str = Field(min_length=1)
    assets_digest: Digest
    tokenizer_digest: Digest
    input_policy: Literal[2] = 2
    pooling: Literal["cls-l2"] = "cls-l2"
    precision: Literal["float32"] = "float32"
    quantization: Literal["none"] = "none"
    numerical_policy: Literal[1] = 1
    onnxruntime_version: str = Field(min_length=1)
    numpy_version: str = Field(min_length=1)
    tokenizers_version: str = Field(min_length=1)
    onnx_version: str = Field(min_length=1)
    admission_threshold: FiniteFloat = Field(strict=True)


class NumericalEnvironment(FrozenModel):
    python: str
    onnxruntime: str
    numpy: str
    tokenizers: str
    onnx: str
    device: Literal["cpu"] = "cpu"
    machine: str
    processor: str


class ScoringText(FrozenModel):
    input_id: str = Field(min_length=1)
    text: str


class TokenOmission(FrozenModel):
    input_id: str
    observed_tokens: int = Field(strict=True, gt=8192)
    limit: Literal[8192] = 8192


class ScoredCandidate(FrozenModel):
    window_id: str
    score: FiniteFloat = Field(strict=True)


class DenseRanking(FrozenModel):
    facet_id: str
    candidates: tuple[ScoredCandidate, ...] = Field(max_length=DENSE_LIMIT)

    @model_validator(mode="after")
    def validate_order(self) -> Self:
        ids = [item.window_id for item in self.candidates]
        if len(set(ids)) != len(ids):
            raise ValueError("Duplicate dense candidate identity.")
        if any(not -1.00001 <= item.score <= 1.00001 for item in self.candidates):
            raise ValueError("Dense cosine score is outside its numerical range.")
        if (
            tuple(
                sorted(self.candidates, key=lambda item: (-item.score, item.window_id))
            )
            != self.candidates
        ):
            raise ValueError("Dense candidates are not in deterministic score order.")
        return self


class NumericalDiagnostics(FrozenModel):
    startup_seconds: FiniteFloat = Field(ge=0)
    corpus_seconds: FiniteFloat = Field(ge=0)
    query_seconds: FiniteFloat = Field(ge=0)
    rerank_seconds: FiniteFloat = Field(ge=0)
    elapsed_seconds: FiniteFloat = Field(ge=0)
    peak_memory_bytes: int = Field(strict=True, ge=0)


class SectionVector(FrozenModel):
    """A normalized little-endian float32 embedding bound to its exact input."""

    input_id: Digest
    model: Digest
    data: str = Field(min_length=5464, max_length=5464)

    @model_validator(mode="after")
    def validate_vector(self) -> Self:
        values = struct.unpack("<1024f", self.bytes_value())
        if not math.isclose(sum(value * value for value in values), 1.0, abs_tol=1e-4):
            raise ValueError("Invalid section vector norm or nonfinite component.")
        return self

    def bytes_value(self) -> bytes:
        raw = base64.b64decode(self.data, validate=True)
        if len(raw) != 4096:
            raise ValueError("Invalid section vector dimension.")
        return raw


class DenseRequest(FrozenModel):
    reuse: tuple[SectionVector, ...] = Field(default=(), max_length=8192)
    return_vectors: bool = False
    phase: Literal["dense"] = "dense"
    identity: NumericalIdentity
    windows: tuple[ScoringText, ...]
    facets: tuple[ScoringText, ...]

    @model_validator(mode="after")
    def validate_ids(self) -> Self:
        _unique(
            tuple(item.input_id for item in self.windows)
            + tuple(item.input_id for item in self.reuse),
            "dense windows",
        )
        if self.return_vectors and any(
            item.input_id != digest_payload(item.text) for item in self.windows
        ):
            raise ValueError("Section encoder input hash mismatch.")
        if any(
            item.model != digest_payload(self.identity.model_dump())
            for item in self.reuse
        ):
            raise ValueError("Cached section vector identity mismatch.")
        _unique(tuple(item.input_id for item in self.facets), "dense facets")
        return self

    @property
    def input_digest(self) -> str:
        return digest_payload(self.model_dump(mode="json"))


class DenseResult(FrozenModel):
    encoded: tuple[SectionVector, ...] = Field(default=(), max_length=8192)
    phase: Literal["dense"] = "dense"
    input_digest: Digest
    identity: NumericalIdentity
    environment: NumericalEnvironment
    dimensions: Literal[1024] = 1024
    prepared_windows: tuple[str, ...]
    rankings: tuple[DenseRanking, ...]
    window_omissions: tuple[TokenOmission, ...] = ()
    facet_omissions: tuple[TokenOmission, ...] = ()
    diagnostics: NumericalDiagnostics

    def validate_request(
        self, request: DenseRequest, deadline: float | None = None
    ) -> None:
        _binding(self.input_digest, self.identity, self.environment, request)
        _partition(
            tuple(item.input_id for item in request.windows)
            + tuple(item.input_id for item in request.reuse),
            self.prepared_windows,
            tuple(item.input_id for item in self.window_omissions),
        )
        _partition(
            tuple(item.input_id for item in request.facets),
            tuple(item.facet_id for item in self.rankings),
            tuple(item.input_id for item in self.facet_omissions),
        )
        encoded = {item.input_id for item in self.encoded}
        expected = set(self.prepared_windows).difference(
            item.input_id for item in request.reuse
        )
        if (
            (request.return_vectors and encoded != expected)
            or len(encoded) != len(self.encoded)
            or any(
                item.model != digest_payload(request.identity.model_dump())
                for item in self.encoded
            )
        ):
            raise ValueError(
                "Returned section vectors differ from prepared encoder misses."
            )
        prepared = set(self.prepared_windows)
        for ranking in within_compilation_deadline(self.rankings, deadline):
            if any(item.window_id not in prepared for item in ranking.candidates):
                raise ValueError("Dense result names an unprepared window.")
            if len(ranking.candidates) != min(DENSE_LIMIT, len(self.prepared_windows)):
                raise ValueError("Dense result silently reduced candidate coverage.")


class RerankPair(FrozenModel):
    pair_id: str
    role_id: str
    facet_id: str
    window_id: str
    query: str
    passage: str


class RerankRequest(FrozenModel):
    phase: Literal["rerank"] = "rerank"
    identity: NumericalIdentity
    pairs: tuple[RerankPair, ...]

    @model_validator(mode="after")
    def validate_pairs(self) -> Self:
        _unique(tuple(item.pair_id for item in self.pairs), "rerank pairs")
        counts: dict[str, int] = {}
        for pair in self.pairs:
            counts[pair.role_id] = counts.get(pair.role_id, 0) + 1
        if any(count > PAIR_LIMIT for count in counts.values()):
            raise ValueError("Rerank pair limit exceeded for a role.")
        return self

    @property
    def input_digest(self) -> str:
        return digest_payload(self.model_dump(mode="json"))


class PairScore(FrozenModel):
    pair_id: str
    score: FiniteFloat = Field(strict=True)


class RerankResult(FrozenModel):
    phase: Literal["rerank"] = "rerank"
    input_digest: Digest
    identity: NumericalIdentity
    environment: NumericalEnvironment
    scores: tuple[PairScore, ...]
    omissions: tuple[TokenOmission, ...] = ()
    diagnostics: NumericalDiagnostics

    def validate_request(self, request: RerankRequest) -> None:
        _binding(self.input_digest, self.identity, self.environment, request)
        _partition(
            tuple(item.pair_id for item in request.pairs),
            tuple(item.pair_id for item in self.scores),
            tuple(item.input_id for item in self.omissions),
        )


def _unique(values: tuple[str, ...], label: str) -> None:
    if len(values) != len(set(values)):
        raise ValueError(f"Duplicate identities in {label}.")


def _partition(
    expected: tuple[str, ...], present: tuple[str, ...], omitted: tuple[str, ...]
) -> None:
    _unique((*present, *omitted), "numerical output")
    if set(expected) != set(present) | set(omitted):
        raise ValueError("Numerical output has missing or unknown identities.")


def _binding(
    digest: str,
    identity: NumericalIdentity,
    environment: NumericalEnvironment,
    request: DenseRequest | RerankRequest,
) -> None:
    if digest != request.input_digest or identity != request.identity:
        raise ValueError("Numerical result input/model binding mismatch.")
    if (
        environment.onnxruntime,
        environment.numpy,
        environment.tokenizers,
        environment.onnx,
    ) != (
        identity.onnxruntime_version,
        identity.numpy_version,
        identity.tokenizers_version,
        identity.onnx_version,
    ):
        raise ValueError("Numerical runtime disagrees with prepared runtime identity.")

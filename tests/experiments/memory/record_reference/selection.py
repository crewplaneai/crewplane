"""Frozen semantic context, distinct from numerical validation evidence."""

from typing import Annotated, Literal, Self

from pydantic import Field, FiniteFloat, model_validator

from crewplane.core.memory.policy import MAX_FACETS
from crewplane.core.memory.query import MemoryQuery
from crewplane.core.memory.scoring import (
    NumericalDiagnostics,
    NumericalEnvironment,
    NumericalIdentity,
    TokenOmission,
)

from .lexical import BM25Evidence, LexicalStatistics, RetrievalCorpus
from .models import Digest, FrozenModel, MemoryRevision
from .sources import SourceWindow


class FacetSupport(FrozenModel):
    facet_id: str
    rerank_score: FiniteFloat
    lexical_score: FiniteFloat = Field(ge=0)
    lexical_evidence: BM25Evidence


class AdmittedWindow(FrozenModel):
    window: SourceWindow
    fusion_score: FiniteFloat = Field(gt=0, le=9 / 61)
    support: tuple[FacetSupport, ...] = Field(min_length=1, max_length=4)


class SelectedMemory(FrozenModel):
    record_id: str
    revision: MemoryRevision
    windows: tuple[AdmittedWindow, ...] = Field(min_length=1, max_length=128)


def selected_statistics(
    corpus: RetrievalCorpus, selected: tuple[SelectedMemory, ...]
) -> LexicalStatistics | None:
    if not selected:
        return None
    windows = [entry for item in selected for entry in item.windows]
    fields = {(entry.window.record_id, entry.window.kind) for entry in windows}
    terms = {
        term.term
        for entry in windows
        for support in entry.support
        for term in support.lexical_evidence.terms
    }
    statistics = corpus.index.statistics
    return statistics.model_copy(
        update={
            "frequencies": tuple(
                row for row in statistics.frequencies if row.term in terms
            ),
            "lengths": tuple(
                row for row in statistics.lengths if (row.record_id, row.kind) in fields
            ),
        }
    )


class BoundTokenOmission(TokenOmission):
    input_digest: Digest


class EncoderWindowOmission(BoundTokenOmission):
    phase: Literal["encoder-window"] = "encoder-window"
    window: SourceWindow


class EncoderFacetOmission(BoundTokenOmission):
    phase: Literal["encoder-facet"] = "encoder-facet"
    facet_id: str


class OmittedRerankerPair(BoundTokenOmission):
    facet_id: str


class RerankerOmission(FrozenModel):
    phase: Literal["reranker-pair"] = "reranker-pair"
    node_id: str = Field(min_length=1)
    window: SourceWindow
    passage: str
    pairs: tuple[OmittedRerankerPair, ...] = Field(min_length=1, max_length=MAX_FACETS)


FrozenTokenOmission = Annotated[
    EncoderWindowOmission | EncoderFacetOmission | RerankerOmission,
    Field(discriminator="phase"),
]


def omitted_input_ids(omissions: tuple[FrozenTokenOmission, ...]) -> tuple[str, ...]:
    identities: list[str] = []
    for omission in omissions:
        if omission.phase == "reranker-pair":
            identities.extend(pair.input_id for pair in omission.pairs)
        else:
            identities.append(omission.input_id)
    return tuple(identities)


class SelectionLimit(FrozenModel):
    kind: Literal["query", "tokenizer", "candidate", "record", "characters", "empty"]
    reason: str
    identities: tuple[str, ...] = ()
    token_omissions: tuple[FrozenTokenOmission, ...] = ()

    @model_validator(mode="after")
    def validate_token_omissions(self) -> Self:
        if self.kind == "tokenizer":
            if not self.token_omissions or self.identities != omitted_input_ids(
                self.token_omissions
            ):
                raise ValueError(
                    "Tokenizer limit must retain bound token observations."
                )
        elif self.token_omissions:
            raise ValueError("Token observations belong only to tokenizer limits.")
        return self


class MemorySelection(FrozenModel):
    node_id: str
    role: Literal["executor", "reviewer"]
    query: MemoryQuery
    max_records: int = Field(strict=True, gt=0)
    max_chars: int = Field(strict=True, gt=0)
    append_after_fragment_count: int = Field(strict=True, ge=0)
    retrieval_revision: Literal[2] = 2
    rendering_revision: Literal[2] = 2
    configured_policy: Literal["source-preserving-hybrid-v2"] = (
        "source-preserving-hybrid-v2"
    )
    numerical_identity: NumericalIdentity | None = None
    numerical_environment: NumericalEnvironment | None = None
    scored_corpus_digest: Digest | None = None
    statistics: LexicalStatistics | None = None
    scoring_diagnostics: tuple[NumericalDiagnostics, ...] = ()
    compilation_elapsed_seconds: FiniteFloat | None = Field(default=None, ge=0)
    selected: tuple[SelectedMemory, ...] = ()
    rendered: str = ""
    rendered_chars: int = Field(default=0, strict=True, ge=0)
    limits: tuple[SelectionLimit, ...] = ()

    @property
    def omissions(self) -> tuple[str, ...]:
        return tuple(item.reason for item in self.limits)

    @model_validator(mode="after")
    def validate_frozen_selection(self) -> Self:
        from .selection_validation import validate_selection

        validate_selection(self)
        return self

    def semantic_payload(self) -> dict[str, object]:
        return {
            "node_id": self.node_id,
            "role": self.role,
            "max_records": self.max_records,
            "max_chars": self.max_chars,
            "append_after_fragment_count": self.append_after_fragment_count,
            "query": self.query.semantic_payload(),
            "retrieval_revision": self.retrieval_revision,
            "rendering_revision": self.rendering_revision,
            "configured_policy": self.configured_policy,
            "numerical_identity": self.numerical_identity.model_dump(mode="json")
            if self.numerical_identity
            else None,
            "numerical_environment": self.numerical_environment.model_dump(mode="json")
            if self.numerical_environment
            else None,
            "selected": [
                {
                    "record_id": item.record_id,
                    "revision_id": item.revision.revision_id,
                    "content_digest": item.revision.content_digest,
                    "evidence_digest": item.revision.evidence_digest,
                    "windows": [
                        window.window.model_dump(mode="json") for window in item.windows
                    ],
                }
                for item in self.selected
            ],
            "rendered": self.rendered,
        }

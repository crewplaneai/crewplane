"""Occurrence-aware fielded BM25 over current accepted source content only."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cached_property
from heapq import nsmallest
from typing import Self

from pydantic import Field, FiniteFloat, model_validator

from crewplane.core.memory.policy import (
    IDENTIFIER_LIMIT,
    LEXICAL_LIMIT,
    within_compilation_deadline,
)
from crewplane.core.memory.query import normalized_token_ranges, tokens

from .models import Digest, FrozenModel, MemorySnapshot, digest_payload
from .sources import SourceInventory, SourceKind, SourceWindow, build_inventory

FIELD_WEIGHTS: dict[SourceKind, float] = {
    "title": 2.0,
    "tags": 2.0,
    "body": 1.0,
    "qualifications": 1.0,
    "evidence": 1.0,
}


class RecordFieldLength(FrozenModel):
    record_id: str
    kind: SourceKind
    length: int = Field(strict=True, ge=0)


class TermFrequency(FrozenModel):
    term: str
    documents: int = Field(strict=True, gt=0)


class FieldAverage(FrozenModel):
    kind: SourceKind
    length: FiniteFloat = Field(ge=0)


class LexicalStatistics(FrozenModel):
    """Corpus counts and averages with the term and field rows needed for scoring."""

    record_count: int = Field(strict=True, ge=0)
    frequencies: tuple[TermFrequency, ...]
    averages: tuple[FieldAverage, ...]
    lengths: tuple[RecordFieldLength, ...]

    @model_validator(mode="after")
    def validate_statistics(self) -> Self:
        if len({item.term for item in self.frequencies}) != len(self.frequencies):
            raise ValueError("Duplicate document-frequency term.")
        if any(item.documents > self.record_count for item in self.frequencies):
            raise ValueError("Document frequency exceeds corpus count.")
        if len({item.kind for item in self.averages}) != len(FIELD_WEIGHTS) or len(
            self.averages
        ) != len(FIELD_WEIGHTS):
            raise ValueError("Statistics require exactly one average per field.")
        lengths = {(item.record_id, item.kind): item.length for item in self.lengths}
        records = {item.record_id for item in self.lengths}
        if len(lengths) != len(self.lengths) or len(records) > self.record_count:
            raise ValueError("Invalid record field length identities.")
        for average in self.averages:
            retained = [
                item.length for item in self.lengths if item.kind == average.kind
            ]
            minimum = sum(retained) / self.record_count if self.record_count else 0.0
            if minimum > average.length or (
                len(retained) == self.record_count and minimum != average.length
            ):
                raise ValueError("Field average disagrees with frozen record lengths.")
        return self


class ScoredWindow(FrozenModel):
    window_id: Digest
    score: FiniteFloat = Field(gt=0)


@dataclass(frozen=True)
class LexicalIndex:
    inventory: SourceInventory
    statistics: LexicalStatistics
    occurrences: dict[str, Counter[str]]
    identifiers: dict[str, frozenset[str]]
    document_frequencies: dict[str, int]
    average_lengths: dict[SourceKind, float]
    field_lengths: dict[tuple[str, SourceKind], int]

    def score_window(self, window: SourceWindow, terms: tuple[str, ...]) -> float:
        average = self.average_lengths[window.kind]
        if not average:
            return 0.0
        length = self.field_lengths[window.record_id, window.kind]
        found = self.occurrences[window.window_id]
        normalization = 1.2 * (1 - 0.75 + 0.75 * length / average)
        frequencies = self.document_frequencies
        return FIELD_WEIGHTS[window.kind] * sum(
            math.log1p(
                (self.statistics.record_count - frequencies[term] + 0.5)
                / (frequencies[term] + 0.5)
            )
            * found[term]
            * 2.2
            / (found[term] + normalization)
            for term in sorted(set(terms))
            if found[term]
        )


@dataclass(frozen=True)
class RetrievalCorpus:
    """Share one index across roles that score against the same frozen snapshot."""

    snapshot: MemorySnapshot
    deadline: float | None = None

    @cached_property
    def has_accepted_records(self) -> bool:
        return any(record.accepted_revision for record in self.snapshot.records)

    @cached_property
    def accepted_digest(self) -> str:
        return digest_payload(
            [
                (record_id, revision.revision_id, revision.candidate_digest)
                for record_id, revision in within_compilation_deadline(
                    self.index.inventory.revisions, self.deadline
                )
            ]
        )

    @cached_property
    def index(self) -> LexicalIndex:
        return build_lexical_index(
            build_inventory(self.snapshot, self.deadline), self.deadline
        )


def occurrences(text: str) -> tuple[str, ...]:
    """Count each normalized whole token and distinct components per occurrence."""
    return tuple(
        term
        for token, _, _ in normalized_token_ranges(text)
        for term in tokens(token)[0]
    )


def build_lexical_index(
    inventory: SourceInventory, deadline: float | None = None
) -> LexicalIndex:
    lengths = {
        (record_id, kind): 0
        for record_id, _ in inventory.revisions
        for kind in FIELD_WEIGHTS
    }
    documents: dict[str, set[str]] = {}
    source_tokens = {}
    for source in within_compilation_deadline(inventory.sources, deadline):
        indexed = tuple(
            (start, end, tokens(token))
            for token, start, end in normalized_token_ranges(source.text)
        )
        source_tokens[source.source_id] = indexed
        counts = Counter(term for _, _, (terms, _) in indexed for term in terms)
        lengths[source.record_id, source.kind] += counts.total()
        for term in counts:
            documents.setdefault(term, set()).add(source.record_id)
    window_tokens = {
        window.window_id: tuple(
            found
            for start, end, found in source_tokens[window.source_id]
            if start >= window.start and end <= window.end
        )
        for window in within_compilation_deadline(inventory.windows, deadline)
    }
    count = len(inventory.revisions)
    statistics = LexicalStatistics(
        record_count=count,
        frequencies=tuple(
            TermFrequency(term=term, documents=len(records))
            for term, records in sorted(documents.items())
        ),
        lengths=tuple(
            RecordFieldLength(record_id=record, kind=kind, length=length)
            for (record, kind), length in sorted(lengths.items())
        ),
        averages=tuple(
            FieldAverage(
                kind=kind,
                length=sum(
                    length for (_, field), length in lengths.items() if field == kind
                )
                / count
                if count
                else 0.0,
            )
            for kind in FIELD_WEIGHTS
        ),
    )
    return LexicalIndex(
        inventory=inventory,
        statistics=statistics,
        occurrences={
            window.window_id: Counter(
                term for found, _ in window_tokens[window.window_id] for term in found
            )
            for window in within_compilation_deadline(inventory.windows, deadline)
        },
        identifiers={
            window.window_id: frozenset(
                identifier
                for _, identifiers in window_tokens[window.window_id]
                for identifier in identifiers
            )
            for window in within_compilation_deadline(inventory.windows, deadline)
        },
        document_frequencies={
            row.term: row.documents
            for row in within_compilation_deadline(statistics.frequencies, deadline)
        },
        average_lengths={row.kind: row.length for row in statistics.averages},
        field_lengths=lengths,
    )


def lexical_candidates(
    index: LexicalIndex, terms: tuple[str, ...], deadline: float | None = None
) -> tuple[ScoredWindow, ...]:
    def scored_windows() -> Iterator[ScoredWindow]:
        for window in within_compilation_deadline(index.inventory.windows, deadline):
            score = index.score_window(window, terms)
            if score > 0:
                yield ScoredWindow(window_id=window.window_id, score=score)

    return tuple(
        nsmallest(
            LEXICAL_LIMIT,
            scored_windows(),
            key=lambda item: (-item.score, item.window_id),
        )
    )


def identifier_candidates(
    index: LexicalIndex, identifiers: tuple[str, ...], deadline: float | None = None
) -> tuple[ScoredWindow, ...]:
    if not identifiers:
        return ()
    sought = set(identifiers)
    scores = (
        ScoredWindow(window_id=identity, score=float(len(sought & found)))
        for identity, found in within_compilation_deadline(
            index.identifiers.items(), deadline
        )
        if sought & found
    )
    return tuple(
        nsmallest(
            IDENTIFIER_LIMIT, scores, key=lambda item: (-item.score, item.window_id)
        )
    )


class WindowTermCount(FrozenModel):
    term: str
    count: int = Field(strict=True, gt=0)


class BM25Evidence(FrozenModel):
    """Selected window's calculation inputs; corpus statistics remain unsigned."""

    window_id: Digest
    record_id: str
    kind: SourceKind
    terms: tuple[WindowTermCount, ...]

    @model_validator(mode="after")
    def validate_unique_terms(self) -> Self:
        if len({item.term for item in self.terms}) != len(self.terms):
            raise ValueError("Duplicate window term count.")
        return self

    def score(self, statistics: LexicalStatistics) -> float:
        lengths = {
            (item.record_id, item.kind): item.length for item in statistics.lengths
        }
        length = lengths.get((self.record_id, self.kind))
        if length is None or sum(item.count for item in self.terms) > length:
            raise ValueError("Window term counts exceed the owning field.")
        averages = {item.kind: item.length for item in statistics.averages}
        average = averages[self.kind]
        if not average:
            if self.terms:
                raise ValueError("Nonempty window in empty corpus field.")
            return 0.0
        frequencies = {item.term: item.documents for item in statistics.frequencies}
        if any(item.term not in frequencies for item in self.terms):
            raise ValueError("Window term is absent from corpus statistics.")
        normalization = 1.2 * (1 - 0.75 + 0.75 * length / average)
        return FIELD_WEIGHTS[self.kind] * sum(
            math.log1p(
                (statistics.record_count - frequencies[item.term] + 0.5)
                / (frequencies[item.term] + 0.5)
            )
            * item.count
            * 2.2
            / (item.count + normalization)
            for item in self.terms
        )


def frozen_bm25(
    index: LexicalIndex, window: SourceWindow, terms: tuple[str, ...]
) -> BM25Evidence:
    counts = index.occurrences[window.window_id]
    return BM25Evidence(
        window_id=window.window_id,
        record_id=window.record_id,
        kind=window.kind,
        terms=tuple(
            WindowTermCount(term=term, count=counts[term])
            for term in sorted(set(terms))
            if counts[term]
        ),
    )

"""Small per-case support/oracle receipts, separate from retrieval inputs.

These helpers do not invoke an answerer, choose an evaluator, aggregate benchmark
metrics, or turn absent outputs into scores. Real data contracts must be pinned
before using them for opt-in acceptance work.
"""

from dataclasses import dataclass
from typing import Literal

from tests.experiments.memory.record_reference.models import MemoryRevision
from tests.experiments.memory.record_reference.sources import (
    SourceWindow,
    merge_ranges,
    revision_sources,
    windows_for_source,
)


@dataclass(frozen=True)
class RequiredRange:
    source_id: str
    start: int
    end: int

    def __post_init__(self) -> None:
        if not self.source_id or self.start < 0 or self.end <= self.start:
            raise ValueError("Support annotation requires a nonempty source range.")


@dataclass(frozen=True)
class SupportReceipt:
    required: tuple[RequiredRange, ...]
    retained: tuple[bool, ...]
    candidates: tuple[bool, ...]
    admitted: tuple[bool, ...]
    packed: tuple[bool, ...]
    first_loss: Literal["retained-source", "candidate", "admission", "packing"] | None


def support_receipt(
    required: tuple[RequiredRange, ...],
    retained: tuple[SourceWindow, ...],
    candidates: tuple[SourceWindow, ...],
    admitted: tuple[SourceWindow, ...],
    packed: tuple[SourceWindow, ...],
) -> SupportReceipt:
    if not required:
        raise ValueError("No-evidence cases require their own abstention contract.")
    coverage = tuple(
        tuple(_covered(item, windows) for item in required)
        for windows in (retained, candidates, admitted, packed)
    )
    loss = next(
        (
            stage
            for stage, results in zip(
                ("retained-source", "candidate", "admission", "packing"),
                coverage,
                strict=True,
            )
            if not all(results)
        ),
        None,
    )
    return SupportReceipt(required, *coverage, loss)


def _covered(required: RequiredRange, windows: tuple[SourceWindow, ...]) -> bool:
    return any(
        start <= required.start and end >= required.end
        for start, end in merge_ranges(
            tuple(
                (window.start, window.end)
                for window in windows
                if window.source_id == required.source_id
            )
        )
    )


def delivered_sources(
    bundles: tuple[tuple[str, MemoryRevision, tuple[SourceWindow, ...]], ...],
) -> tuple[SourceWindow, ...]:
    """Count whole rendered lessons, not just windows that nominated them."""
    result = []
    for identity, revision, contributing in bundles:
        result.extend(
            window
            for source in revision_sources(identity, revision)
            if source.kind != "evidence"
            for window in windows_for_source(source)
        )
        result.extend(window for window in contributing if window.kind == "evidence")
    return tuple(result)


@dataclass(frozen=True)
class OracleInput:
    case_id: str
    answerer_identity: str
    prompt_digest: str
    evaluator_identity: str
    rendered_evidence: str
    budget_chars: int

    def __post_init__(self) -> None:
        if (
            not all(
                (
                    self.case_id,
                    self.answerer_identity,
                    self.prompt_digest,
                    self.evaluator_identity,
                )
            )
            or self.budget_chars <= 0
        ):
            raise ValueError("Oracle diagnostic requires pinned identities and budget.")

    @property
    def delivery_chars(self) -> int:
        return len(self.rendered_evidence)

    @property
    def budget_sufficient(self) -> bool:
        return self.delivery_chars <= self.budget_chars

    def require_fitting_evidence(self) -> str:
        if not self.budget_sufficient:
            raise ValueError("Complete sufficient oracle evidence exceeds its budget.")
        return self.rendered_evidence


@dataclass(frozen=True)
class OracleOutcome:
    input: OracleInput
    first_answer: str | None = None
    reader_error: str | None = None
    evaluator_error: str | None = None
    evaluation: str | None = None

    @property
    def status(self) -> str:
        if not self.input.budget_sufficient:
            return "insufficient-oracle-budget"
        if self.reader_error is not None:
            return "reader-failure"
        if self.first_answer is None:
            return "missing-answer"
        if self.evaluator_error is not None:
            return "evaluator-failure"
        if self.evaluation is None:
            return "missing-evaluation"
        return "evaluated-oracle-only"

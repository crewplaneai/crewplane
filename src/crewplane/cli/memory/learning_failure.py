"""Construct and deliver extraction failures without publishing a learning report."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from .learning_rendering import render_body
from .learning_report import emit, emit_provider_diagnostic

if TYPE_CHECKING:
    from rich.console import Console

    from crewplane.core.memory.learning import LearningOutcome

type FailureCode = Literal[
    "attempt_unavailable",
    "evidence_or_artifact_unavailable",
    "missing_extractor",
    "invalid_output",
    "extractor_timeout",
    "provider_failure",
]


def failed_extraction(
    outcome: LearningOutcome, reason: FailureCode, exit_code: int | None = None
) -> LearningOutcome:
    """Record the failure reason without retaining provider output."""
    details = {
        "attempt_unavailable": "The learning attempt could not be locked or recorded",
        "evidence_or_artifact_unavailable": "A required retained artifact could not be verified",
        "missing_extractor": "The selected extractor is unavailable",
        "invalid_output": "The candidate document, size, or evidence reference is invalid",
        "extractor_timeout": "The extractor timed out",
        "provider_failure": (
            f"Exit code {exit_code}"
            if exit_code is not None
            else "The extractor provider failed"
        ),
    }
    return outcome.model_copy(
        update={
            "extraction_status": "failed",
            "extraction_reason_code": reason,
            "extraction_reason": details[reason],
        }
    )


def deliver_failure(
    console: Console,
    initial: LearningOutcome,
    outcome: LearningOutcome,
    diagnostic: str | None,
) -> LearningOutcome:
    """Write both messages in one worker operation so cancellation drains both."""
    try:
        emit_provider_diagnostic(console, diagnostic)
    except (ValueError, OSError):
        # A failed terminal probe has the same boundary as an extraction error.
        outcome = failed_extraction(initial, "evidence_or_artifact_unavailable")
    delivered = emit(console, render_body(outcome))
    return outcome.model_copy(
        update={"terminal_delivery": "emitted" if delivered else "failed"}
    )

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from crewplane.architecture.contracts.invocation_failures import (
    ADVICE_BY_KIND,
    InvocationFailureError,
    InvocationFailureSummary,
)

__all__ = [
    "InvocationFailureError",
    "build_adapter_invocation_failure_error",
    "build_output_extraction_failure_error",
    "build_quota_failure_error",
]


def build_adapter_invocation_failure_error(
    message: str,
    log_file: Path | None,
    returncode: int | None = None,
    classification: InvocationFailureSummary | None = None,
) -> InvocationFailureError:
    summary = InvocationFailureSummary(
        kind=classification.kind if classification else "provider_error",
        phase=classification.phase if classification else "provider_transport",
        source=classification.source if classification else "none",
        message=message,
        advice="The configured invoker reported a provider failure.",
        condensed=False,
    )
    prefix = f"Exit code {returncode}" if returncode else "provider invocation failed"
    return InvocationFailureError(prefix, summary, log_file, returncode=returncode)


def build_output_extraction_failure_error(
    cli_executable: str,
    extraction_status: str,
) -> InvocationFailureError:
    summary = InvocationFailureSummary(
        kind="malformed_provider_output",
        phase="provider_output",
        source="none",
        message=extraction_status,
        advice=ADVICE_BY_KIND["malformed_provider_output"],
        condensed=False,
    )
    return InvocationFailureError(
        f"{cli_executable} output extraction failed",
        summary,
        None,
    )


def build_quota_failure_error(
    prefix: str,
    summary: InvocationFailureSummary,
    returncode: int,
    log_file: Path | None,
    last_non_quota_failure: InvocationFailureSummary | None = None,
) -> InvocationFailureError:
    if summary.kind != "quota_or_rate_limit":
        summary = replace(
            summary,
            kind="quota_or_rate_limit",
            phase="provider_transport",
            advice=ADVICE_BY_KIND["quota_or_rate_limit"],
        )
    if last_non_quota_failure is not None:
        prefix = (
            f"{prefix}; last distinct non-quota failure: "
            f"{last_non_quota_failure.message}"
        )
    error = InvocationFailureError(prefix, summary, log_file, returncode=returncode)
    error.last_non_quota_failure = last_non_quota_failure
    if last_non_quota_failure is not None:
        error.add_note(
            "Last distinct non-quota failure before quota retries: "
            f"{last_non_quota_failure.message}"
        )
    return error

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Literal, Self

from rich.console import Console

from crewplane.architecture.contracts.invocation_failures import InvocationFailureError
from crewplane.artifacts.memory.io import complete_memory_io
from crewplane.artifacts.memory.receipts import (
    ExtractionAttempt,
    ExtractionReceipt,
    save_extraction,
)
from crewplane.cli.run.completion import CompletedRun, RunArtifactLocations
from crewplane.cli.run.execution import execute_workflow_run
from crewplane.cli.run.observability import WorkflowCancelledByUser
from crewplane.cli.run.resume import workflow_identity_for_source
from crewplane.core.config import Config
from crewplane.core.memory.candidates import CandidateDocument, parse_candidates
from crewplane.core.memory.learning import Proposal
from crewplane.core.memory.packets import EvidencePacket
from crewplane.core.preflight.source import PreflightWorkflowSource
from crewplane.runtime.agent.process.drain import unconfirmed_process_cleanup
from crewplane.runtime.exception_chain import find_exception

from .children import child_config, child_source
from .extraction_verification import MemoryChild, verified_child_output

type CandidateClassifier = Callable[[CandidateDocument], tuple[Proposal, ...]]

_UNCONFIRMED_CLEANUP_MESSAGE = (
    "Memory extraction cleanup or execution-lock release is unconfirmed; "
    "parent manifest is unchanged."
)


class ExtractionCleanupError(RuntimeError):
    """The extractor did not confirm required cleanup or execution-lock release."""


@dataclass(frozen=True)
class ExtractionResult:
    """Validated proposals or a failure reason, with a child key if known."""

    proposals: tuple[Proposal, ...] | None = None
    reason: str = ""
    child_key: str | None = None
    exit_code: int | None = None
    provider_diagnostic: str | None = field(default=None, repr=False)
    child_summary: Path | None = None

    @classmethod
    def provider_failure(
        cls,
        error: BaseException | None,
        child_key: str | None,
        child_summary: Path | None = None,
    ) -> Self:
        failure = find_exception(error, InvocationFailureError)
        return cls(
            reason="provider_failure",
            child_key=child_key,
            exit_code=failure.returncode if failure else None,
            provider_diagnostic=failure.summary.message if failure else None,
            child_summary=child_summary,
        )


def retained_extraction_result(
    state_dir: Path, receipt: ExtractionReceipt, expected: MemoryChild
) -> str:
    """Read verified canonical output without invoking the provider or writing.

    The caller owns the parent extraction-attempt lock. Require a completion-
    eligible receipt and verify the child identity, host evidence, node state,
    and output artifact in that order. Cleanup failures raise
    ExtractionCleanupError; file and validation errors propagate unchanged.
    """
    require_extraction_completion(receipt)
    if not receipt.extraction_run_id or not receipt.extraction_run_key:
        raise ValueError("Missing extraction child identity.")
    return verified_child_output(
        state_dir, receipt.extraction_run_key, receipt.extraction_run_id, expected
    )


async def execute_extraction(
    config: Config,
    parent: CompletedRun,
    packet: EvidencePacket,
    attempt: ExtractionAttempt,
    extractor: str,
    classify: CandidateClassifier,
    memory_context: str,
) -> ExtractionResult:
    """Run the isolated child while the caller holds the extraction-attempt lock.

    Return validated candidates or a reason for ordinary provider failure,
    timeout, or invalid output. Cancellation, unconfirmed cleanup, and
    other errors outside those outcomes propagate.
    """
    if parent.stages_dir is None:
        raise ValueError("Parent artifacts are required for extraction.")
    source = await complete_memory_io(
        partial(child_source, config, extractor, parent.project_root, "extraction")
    )
    # Before a child acquires resources, a completed preflight failure is safe to retry.
    # Execution's finally block replaces these facts with its own cleanup/release result.
    locations = RunArtifactLocations(cleanup_confirmed=True, lock_released=True)
    receipt = ExtractionReceipt(
        packet_digest=packet.packet_digest, provider_status="not_started"
    )
    try:
        await _save_receipt(attempt, receipt)
    except asyncio.CancelledError as exc:
        return await _finalize_failed_extraction(packet, locations, attempt, exc)
    try:
        variables = {
            "memory_evidence": await complete_memory_io(packet.answer_input),
            "memory_context": memory_context,
        }
        child = await _run_extraction_child(
            config, source, parent, variables, locations
        )
    except (Exception, asyncio.CancelledError) as exc:
        return await _finalize_failed_extraction(packet, locations, attempt, exc)
    receipt = await _record_child_completion(packet, locations, child, attempt)
    if not child.can_learn or receipt.provider_status != "succeeded":
        return ExtractionResult.provider_failure(
            child.terminal_error, receipt.extraction_run_key, child.summary_path
        )
    assert child.plan is not None
    expected = MemoryChild(
        "extract",
        extractor,
        child.plan,
        variables,
        workflow_identity_for_source(source, parent.project_root),
        source,
        parent.project_root,
    )
    return await _validate_extraction_result(
        parent.state_dir, receipt, expected, attempt, classify
    )


async def _run_extraction_child(
    config: Config,
    source: PreflightWorkflowSource,
    parent: CompletedRun,
    variables: dict[str, str],
    locations: RunArtifactLocations,
) -> CompletedRun:
    async with asyncio.timeout(config.settings.memory.extraction_timeout_seconds):
        return await execute_workflow_run(
            child_config(config, "extraction"),
            source,
            force=True,
            no_live=True,
            console=Console(quiet=True),
            project_root=parent.project_root,
            state_dir=parent.state_dir,
            runtime_variables=variables,
            defer_terminal_failure=True,
            artifact_locations=locations,
        )


async def _validate_extraction_result(
    state_dir: Path,
    receipt: ExtractionReceipt,
    expected: MemoryChild,
    attempt: ExtractionAttempt,
    classify: CandidateClassifier,
) -> ExtractionResult:
    try:
        markdown = await complete_memory_io(
            partial(retained_extraction_result, state_dir, receipt, expected)
        )
        document = parse_candidates(markdown)
    except (ValueError, OSError):
        return await complete_memory_io(
            partial(_record_invalid_output, attempt, receipt)
        )

    def classify_and_record() -> ExtractionResult:
        try:
            proposals = classify(document)
        except (ValueError, OSError):
            return _record_invalid_output(attempt, receipt)
        save_extraction(
            attempt, receipt.model_copy(update={"validation_status": "succeeded"})
        )
        return ExtractionResult(proposals, child_key=receipt.extraction_run_key)

    # Cancellation must drain classification and its receipt before unlocking.
    return await complete_memory_io(classify_and_record)


def _record_invalid_output(
    attempt: ExtractionAttempt, receipt: ExtractionReceipt
) -> ExtractionResult:
    save_extraction(
        attempt,
        receipt.model_copy(
            update={
                "validation_status": "failed",
                "message": "Invalid candidate document or evidence reference.",
            }
        ),
    )
    return ExtractionResult(
        reason="invalid_output", child_key=receipt.extraction_run_key
    )


async def _finalize_failed_extraction(
    packet: EvidencePacket,
    locations: RunArtifactLocations,
    attempt: ExtractionAttempt,
    exc: Exception | asyncio.CancelledError,
) -> ExtractionResult:
    cleanup = unconfirmed_process_cleanup(exc)
    status: Literal["timeout", "failed"] = (
        "timeout" if isinstance(exc, TimeoutError) else "failed"
    )
    receipt = extraction_attempt_receipt(
        packet,
        locations,
        status,
        "Extractor timed out." if status == "timeout" else "Extractor failed.",
    )
    if cleanup is not None:
        receipt = receipt.model_copy(update={"cleanup_confirmed": False})
    try:
        await _save_receipt(attempt, receipt)
    finally:
        if locations.lock_released is False or locations.cleanup_confirmed is False:
            raise ExtractionCleanupError(_UNCONFIRMED_CLEANUP_MESSAGE) from exc
        if cleanup is not None or isinstance(
            exc, (asyncio.CancelledError, WorkflowCancelledByUser)
        ):
            raise exc
    if status == "timeout":
        return ExtractionResult(
            reason="extractor_timeout", child_key=receipt.extraction_run_key
        )
    return ExtractionResult.provider_failure(exc, receipt.extraction_run_key)


async def _record_child_completion(
    packet: EvidencePacket,
    locations: RunArtifactLocations,
    child: CompletedRun,
    attempt: ExtractionAttempt,
) -> ExtractionReceipt:
    receipt = extraction_attempt_receipt(
        packet,
        locations,
        "succeeded" if child.outcome == "succeeded" else "failed",
        "Extractor failed." if child.terminal_error else None,
    ).model_copy(
        update={
            "manifest_committed": child.manifest_committed,
            "cleanup_confirmed": child.cleanup_confirmed,
            "lock_released": child.lock_released,
            "result_displayed": child.result_displayed,
        }
    )
    try:
        await _save_receipt(attempt, receipt)
    finally:
        if not child.cleanup_confirmed or not child.lock_released:
            raise ExtractionCleanupError(_UNCONFIRMED_CLEANUP_MESSAGE)
    return receipt


def extraction_attempt_receipt(
    packet: EvidencePacket,
    locations: RunArtifactLocations,
    status: Literal["not_started", "succeeded", "failed", "timeout"],
    message: str | None,
) -> ExtractionReceipt:
    """Validate child identity and cleanup facts into an unpersisted receipt."""
    return ExtractionReceipt.model_validate(
        {
            "packet_digest": packet.packet_digest,
            "provider_status": status,
            "extraction_run_key": locations.plan.run_key_name
            if locations.plan
            else None,
            "extraction_run_id": locations.plan.run_id if locations.plan else None,
            "cleanup_confirmed": locations.cleanup_confirmed,
            "lock_released": locations.lock_released,
            "message": message,
        }
    )


def require_extraction_completion(receipt: ExtractionReceipt) -> None:
    """Raise ExtractionCleanupError unless all four completion proofs hold."""
    if not receipt.completion_eligible:
        raise ExtractionCleanupError(
            "Retained memory extraction completion, cleanup or own-handle execution-lock release was not confirmed; canonical output cannot be reused or imported. Parent manifest is unchanged."
        )


async def _save_receipt(attempt: ExtractionAttempt, receipt: ExtractionReceipt) -> None:
    await complete_memory_io(partial(save_extraction, attempt, receipt))

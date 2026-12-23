from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextvars import copy_context
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Literal, Self

from rich.console import Console

from crewplane.adapters.invokers.cli_invoker.capabilities import cli_reasoning_default
from crewplane.architecture.contracts.invocation_failures import InvocationFailureError
from crewplane.artifacts.memory.evidence import (
    NoEligibleEvidence,
)
from crewplane.artifacts.memory.receipts import (
    ExtractionAttempt,
    ExtractionReceipt,
    save_extraction,
)
from crewplane.cli.run.completion import CompletedRun, RunArtifactLocations
from crewplane.cli.run.execution import execute_workflow_run
from crewplane.cli.run.observability import WorkflowCancelledByUser
from crewplane.cli.run.preflight import uses_cli_invoker, uses_mock_invoker
from crewplane.core.config import Config
from crewplane.core.memory.candidates import CandidateDocument, parse_candidates
from crewplane.core.memory.learning import Proposal
from crewplane.core.memory.packets import EvidencePacket
from crewplane.core.preflight.source import PreflightWorkflowSource
from crewplane.core.workflow.markdown import parse_workflow_markdown_text
from crewplane.core.workflow.models import WorkflowPlan
from crewplane.runtime.agent.process.drain import unconfirmed_process_cleanup
from crewplane.runtime.exception_chain import find_exception
from crewplane.version import SCHEMA_VERSION

from .extraction_verification import verified_extraction_output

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


def extraction_source(
    config: Config, extractor: str, project_root: Path
) -> PreflightWorkflowSource:
    """Read the packaged one-node task and select the configured extractor.

    Workflow validation and resource read errors propagate before child allocation.
    """
    path = (
        Path(__file__).resolve().parents[2]
        / "resources"
        / "workflows"
        / "memory-extraction.task.md"
    )
    text = path.read_text(encoding="utf-8").replace(
        "__SCHEMA_VERSION__", SCHEMA_VERSION
    )
    payload = parse_workflow_markdown_text(path, text)
    workflow = WorkflowPlan.model_validate(
        {key: value for key, value in payload.items() if key != "imports"}
    )
    provider = workflow.nodes[0].providers[0]
    provider.provider = extractor
    provider.reasoning = (
        cli_reasoning_default(
            config.agents[extractor], provider.reasoning, project_root
        )
        if uses_cli_invoker(config)
        else None
    )
    return PreflightWorkflowSource.from_workflow(
        workflow, workflow_content=text, root_workflow_path=path
    )


def extraction_config(config: Config) -> Config:
    """Isolate the extraction child and scope its mock fixture to this run."""
    settings = config.settings.model_copy(deep=True)
    settings.memory.learn = False
    settings.workspace.enabled = False
    if uses_mock_invoker(config):
        settings.integrations.invoker.implementation = (
            "crewplane.adapters.invokers.mock:MemoryExtractionMockAdapter"
        )
    return config.model_copy(update={"settings": settings})


def retained_extraction_result(
    state_dir: Path, receipt: ExtractionReceipt, packet: EvidencePacket
) -> str:
    """Read verified canonical output without invoking the provider or writing.

    The caller owns the parent extraction-attempt lock. Require a completion-
    eligible receipt and verify the child identity, host evidence, node state,
    and output artifact in that order. Cleanup failures raise
    ExtractionCleanupError; file and validation errors propagate unchanged.
    """
    require_extraction_completion(receipt)
    return verified_extraction_output(state_dir, receipt, packet)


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
    source = await _complete_extraction_io(
        partial(extraction_source, config, extractor, parent.project_root)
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
        child = await _run_extraction_child(
            config, source, parent, packet, memory_context, locations
        )
    except (Exception, asyncio.CancelledError) as exc:
        return await _finalize_failed_extraction(packet, locations, attempt, exc)
    receipt = await _record_child_completion(packet, locations, child, attempt)
    if not child.can_learn or receipt.provider_status != "succeeded":
        return ExtractionResult.provider_failure(
            child.terminal_error, receipt.extraction_run_key, child.summary_path
        )
    return await _validate_extraction_result(
        parent.state_dir, receipt, packet, attempt, classify
    )


async def _run_extraction_child(
    config: Config,
    source: PreflightWorkflowSource,
    parent: CompletedRun,
    packet: EvidencePacket,
    memory_context: str,
    locations: RunArtifactLocations,
) -> CompletedRun:
    async with asyncio.timeout(config.settings.memory.extraction_timeout_seconds):
        return await execute_workflow_run(
            extraction_config(config),
            source,
            force=True,
            no_live=True,
            console=Console(quiet=True),
            project_root=parent.project_root,
            state_dir=parent.state_dir,
            runtime_variables={
                "memory_evidence": packet.model_dump_json(indent=2),
                "memory_context": memory_context,
            },
            defer_terminal_failure=True,
            artifact_locations=locations,
        )


async def _validate_extraction_result(
    state_dir: Path,
    receipt: ExtractionReceipt,
    packet: EvidencePacket,
    attempt: ExtractionAttempt,
    classify: CandidateClassifier,
) -> ExtractionResult:
    try:
        markdown = await _complete_extraction_io(
            partial(retained_extraction_result, state_dir, receipt, packet)
        )
        document = parse_candidates(markdown)
    except (ValueError, OSError):
        return await _complete_extraction_io(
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
    return await _complete_extraction_io(classify_and_record)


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
    await _complete_extraction_io(partial(save_extraction, attempt, receipt))


async def _complete_extraction_io[T](operation: Callable[[], T]) -> T:
    """Drain file I/O before unlocking, then propagate cancellation with its cause.

    Keep the executor future independent of task cancellation, including runner
    shutdown and repeated cancellation while waiting for the worker.
    NoEligibleEvidence is an expected skip and does not override cancellation.
    """
    worker = asyncio.get_running_loop().run_in_executor(
        None, copy_context().run, operation
    )
    cancelled: asyncio.CancelledError | None = None
    while not worker.done():
        try:
            await asyncio.wait((worker,))
        except asyncio.CancelledError as exc:
            cancelled = exc
    try:
        result = worker.result()
    except NoEligibleEvidence:
        if cancelled is not None:
            raise cancelled from None
        raise
    except Exception as exc:
        if cancelled is not None:
            raise cancelled from exc
        raise
    if cancelled is not None:
        raise cancelled
    return result

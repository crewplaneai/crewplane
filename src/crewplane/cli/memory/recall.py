"""Run or reopen one memory-disabled selector through ordinary workflow history."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from rich.console import Console

from crewplane.artifacts.locks import ResumeLockError
from crewplane.artifacts.memory.completion import read_completion
from crewplane.artifacts.memory.index import keyword_rankings
from crewplane.artifacts.memory.io import complete_memory_io
from crewplane.artifacts.memory.outcomes import STRUCTURED_LIMIT_BYTES
from crewplane.artifacts.memory.work import SOURCE_BYTE_LIMIT
from crewplane.cli.run.completion import (
    CompletedRun,
    RunArtifactLocations,
    persist_memory_completion,
)
from crewplane.cli.run.execution import execute_workflow_run
from crewplane.cli.run.execution_helpers import workspace_real_execution_error
from crewplane.cli.run.observability import WorkflowCancelledByUser
from crewplane.cli.run.preflight import compile_workflow_preview
from crewplane.cli.run.resume import (
    SuccessfulRunLookup,
    build_resume_plan,
    workflow_identity_for_source,
)
from crewplane.core.config import Config, resolve_memory_extractor
from crewplane.core.memory.policy import remaining_compilation_time
from crewplane.core.memory.recall import RecallRequest, recall_request
from crewplane.core.memory.selection import MemorySelection
from crewplane.core.preflight.compiler import structural_preview
from crewplane.core.preflight.models import (
    PreflightCompilationPreview,
    PreflightExecutionPlan,
)
from crewplane.core.preflight.source import PreflightWorkflowSource
from crewplane.core.preflight.staging import CapturedCompilation
from crewplane.runtime.agent.process.drain import unconfirmed_process_cleanup

from .children import child_config, child_source
from .extraction_verification import MemoryChild, verified_child_output

_SELECTOR_LOOKUP = SuccessfulRunLookup(SOURCE_BYTE_LIMIT, STRUCTURED_LIMIT_BYTES)


class RecallCleanupError(RuntimeError):
    """An owned selector did not confirm cleanup or execution-lock release."""


async def resolve_recall(
    captured: CapturedCompilation,
) -> tuple[MemorySelection, ...] | PreflightCompilationPreview | None:
    """Resolve one batch or return a pending preview for read-only callers."""
    deadline = captured.options.memory_deadline
    if deadline is None:
        return None
    execute = captured.options.memory_cache_writable
    pending = len(captured.memory_roles)
    selections: tuple[MemorySelection, ...] | None
    try:
        async with asyncio.timeout(remaining_compilation_time(deadline)):
            request = await complete_memory_io(partial(prepare_request, captured))
            if isinstance(request, tuple):
                selections = request
            else:
                pending = len(request.membership)
                if execute and captured.config.settings.workspace.enabled:
                    preview = await complete_memory_io(
                        partial(structural_preview, captured)
                    )
                    if workspace_real_execution_error(captured.config, preview):
                        return None
                selector = await complete_memory_io(
                    partial(Selector.prepare, captured, request)
                )
                selections = (
                    await selector.execute()
                    if execute
                    else await complete_memory_io(selector.preview)
                )
            remaining_compilation_time(deadline)
    except (ResumeLockError, RecallCleanupError, WorkflowCancelledByUser):
        raise
    except Exception as error:
        if unconfirmed_process_cleanup(error) is not None:
            raise
        selections = None
    if selections is None and not execute:
        return await complete_memory_io(partial(structural_preview, captured, pending))
    return selections


def prepare_request(
    captured: CapturedCompilation,
) -> RecallRequest | tuple[MemorySelection, ...]:
    options = captured.options

    rank = partial(
        keyword_rankings, options.project_root, deadline=options.memory_deadline
    )
    return recall_request(captured.memory_roles, rank, options.memory_deadline)


@dataclass(frozen=True)
class Selector:
    config: Config
    source: PreflightWorkflowSource
    project: Path
    state: Path
    request: RecallRequest
    variables: dict[str, str]
    provider: str

    @classmethod
    def prepare(cls, captured: CapturedCompilation, request: RecallRequest) -> Selector:
        project = captured.options.project_root
        provider = resolve_memory_extractor(
            captured.config, captured.default_memory_extractor
        )
        source = child_source(captured.config, provider, project, "recall")
        return cls(
            child_config(captured.config, "recall"),
            source,
            project,
            captured.options.state_dir,
            request,
            request.variables(instruction_chars=len(source.workflow_content)),
            provider,
        )

    def verified(
        self,
        key: str,
        run_id: str,
        compiled: PreflightCompilationPreview | PreflightExecutionPlan,
    ) -> tuple[MemorySelection, ...]:
        receipt = read_completion(self.state / "execution-stages" / key)
        if (
            not receipt.eligible
            or receipt.outcome != "succeeded"
            or receipt.run_key_name != key
            or receipt.run_id != run_id
            or receipt.workflow_signature != compiled.workflow_signature
            or receipt.default_memory_extractor is not None
        ):
            raise ValueError("Recall completion proof does not match the selector.")
        expected = MemoryChild(
            "recall",
            self.provider,
            compiled,
            self.variables,
            workflow_identity_for_source(self.source, self.project),
            self.source,
            self.project,
        )
        return self.request.resolve(
            verified_child_output(self.state, key, run_id, expected)
        )

    def preview(self) -> tuple[MemorySelection, ...] | None:
        preview = compile_workflow_preview(
            self.config,
            self.source,
            Console(quiet=True),
            True,
            "read_only",
            self.project,
            self.state,
            runtime_variables=self.variables,
        )
        if preview.has_errors() or preview.workflow_signature is None:
            return None
        history = build_resume_plan(
            self.config,
            self.source,
            preview,
            self.project,
            self.state,
            False,
            successful_lookup=_SELECTOR_LOOKUP,
        )
        record = history.decision.successful_run
        if record is None:
            return None
        return self.verified(
            record.manifest.run_key_name,
            record.manifest.run_id,
            preview,
        )

    async def execute(self) -> tuple[MemorySelection, ...]:
        locations = RunArtifactLocations(cleanup_confirmed=True, lock_released=True)
        try:
            async with asyncio.timeout(
                self.config.settings.memory.extraction_timeout_seconds
            ):
                child = await self._run(locations, False)
                if child.matched_run is not None:
                    manifest = child.matched_run.manifest
                    try:
                        if child.matched_preview is None:
                            raise ValueError("Missing compiled selector preview.")
                        return await complete_memory_io(
                            partial(
                                self.verified,
                                manifest.run_key_name,
                                manifest.run_id,
                                child.matched_preview,
                            )
                        )
                    except (OSError, ValueError):
                        child = await self._run(locations, True)
                if (
                    child.outcome != "succeeded"
                    or child.plan is None
                    or not child.can_learn
                ):
                    raise ValueError("Selector did not complete successfully.")
                saved = await complete_memory_io(
                    partial(persist_memory_completion, child)
                )
                if saved.proof_error:
                    raise ValueError(saved.proof_error)
                plan = child.plan
                return await complete_memory_io(
                    partial(
                        self.verified,
                        plan.run_key_name,
                        plan.run_id,
                        plan,
                    )
                )
        except (Exception, asyncio.CancelledError) as exc:
            if (
                not locations.cleanup_confirmed
                or not locations.lock_released
                or unconfirmed_process_cleanup(exc) is not None
            ):
                raise RecallCleanupError(
                    "Recall cleanup or execution-lock release is unconfirmed."
                ) from exc
            raise

    async def _run(self, locations: RunArtifactLocations, force: bool) -> CompletedRun:
        child = await execute_workflow_run(
            self.config,
            self.source,
            force=force,
            successful_lookup=_SELECTOR_LOOKUP,
            no_live=True,
            console=Console(quiet=True),
            project_root=self.project,
            state_dir=self.state,
            runtime_variables=self.variables,
            defer_terminal_failure=True,
            artifact_locations=locations,
        )
        if not child.lock_released or (
            child.kind != "dedupe" and not child.cleanup_confirmed
        ):
            raise RecallCleanupError(
                "Recall cleanup or execution-lock release is unconfirmed."
            )
        if isinstance(child.terminal_error, WorkflowCancelledByUser):
            raise child.terminal_error
        return child

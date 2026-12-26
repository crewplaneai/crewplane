"""Coordinate preflight, owned run execution, terminalization, and completion."""

from __future__ import annotations

import asyncio
import sys
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING

from crewplane.artifacts.locks import acquire_same_context_lock
from crewplane.artifacts.resume.expansions import hydrate_expansions
from crewplane.observability import PersistentRunLogger
from crewplane.runtime.agent.process.drain import ProcessDrainError
from crewplane.runtime.exception_chain import find_exception
from crewplane.runtime.execution import execute_workflow
from crewplane.runtime.workspace.branch_export import fulfill_branch_exports

from .blocking_work import run_blocking_work
from .completion import CompletedRun, CompletionDisplay, persist_memory_completion
from .components import allocate_run_output, build_components_for_run
from .context import build_workflow_run_context
from .execution_helpers import write_initial_run_manifest
from .execution_preflight import compile_run_preflight, materialize_run_plan
from .execution_publication import (
    publish_failure_summary,
    release_and_display_run,
    run_owned_publication,
    settle_run_publication,
    terminalize_cancelled_run_setup,
    terminalize_run_setup,
)
from .execution_resume import hydrate_run_resume, prepare_run_resume
from .observability import (
    EXTERNAL_CANCEL_REASON,
    WorkflowCancelledByUser,
    WorkflowWarningRecorder,
    execute_workflow_with_observability,
    print_end_of_run_summary,
)
from .resume import workflow_identity_for_source
from .terminalization import TerminalizationCoordinator
from .topology import workflow_topology_from_plan, workflow_topology_from_preview

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from rich.console import Console

    from crewplane.architecture.ports import ArtifactStorePort
    from crewplane.architecture.ports.runtime import RuntimeComponents
    from crewplane.artifacts.locks import SameContextLock
    from crewplane.bootstrap import RuntimeConfigSnapshotBuildResult
    from crewplane.core.config import Config
    from crewplane.core.preflight import (
        PreflightCompilationPreview,
        PreflightExecutionPlan,
    )
    from crewplane.core.preflight.secrets import SecretContext
    from crewplane.core.preflight.source import PreflightWorkflowSource
    from crewplane.observability.types import WorkflowTopology

    from .completion import RunArtifactLocations
    from .context import WorkflowRunContext
    from .observability import ExecuteWorkflowCallable, ObservabilityHubFactory
    from .resume import ResumePlan, SuccessfulRunLookup


async def _terminalize_cancellation(
    output: ArtifactStorePort,
    plan: PreflightExecutionPlan,
    warning_recorder: WorkflowWarningRecorder,
    terminalization: TerminalizationCoordinator,
    observability_hub_cls: ObservabilityHubFactory | None,
    display: CompletionDisplay,
) -> None:
    try:
        await terminalize_cancelled_run_setup(
            output,
            plan,
            warning_recorder,
            terminalization,
            EXTERNAL_CANCEL_REASON,
            observability_hub_cls,
        )
    finally:
        display.logger = terminalization.summary_logger


async def run_and_finalize_workflow(
    context: WorkflowRunContext,
    output: ArtifactStorePort,
    components: RuntimeComponents,
    plan: PreflightExecutionPlan,
    secret_context: SecretContext,
    execute_workflow_impl: ExecuteWorkflowCallable,
    warning_recorder: WorkflowWarningRecorder,
    observability_hub_cls: ObservabilityHubFactory | None,
    workflow_identity: str,
    terminalization: TerminalizationCoordinator,
    resumed_node_ids: tuple[str, ...] = (),
    deferred_display: CompletionDisplay | None = None,
) -> None:
    """Execute and terminalize, propagating execution and publication failures.

    Branch exports precede successful terminalization; observer shutdown precedes
    the terminal manifest commit. A deferred display receives the logger and
    successful export records so its caller can print after releasing the lock.
    Otherwise, print the summary here, including on failure or cancellation.
    """
    branch_export_records: tuple[Path, ...] = ()
    display = deferred_display if deferred_display is not None else CompletionDisplay()

    async def complete_scheduler_postconditions(
        effective_plan: PreflightExecutionPlan,
    ) -> None:
        nonlocal branch_export_records
        branch_export_records = await run_owned_publication(
            fulfill_branch_exports,
            effective_plan,
            output,
            resumed_node_ids=resumed_node_ids,
        )

    try:
        logger, cancellation = await settle_run_publication(PersistentRunLogger, output)
        display.logger = logger
        terminalization.bind_summary_logger(logger)
        warning_recorder.bind_logger(logger)
        if cancellation is not None:
            await _terminalize_cancellation(
                output,
                plan,
                warning_recorder,
                terminalization,
                observability_hub_cls,
                display,
            )
            raise cancellation
        await execute_workflow_with_observability(
            components,
            workflow_topology_from_plan(plan),
            plan,
            secret_context,
            output,
            execute_workflow_impl,
            logger,
            warning_recorder,
            observability_hub_cls,
            on_scheduler_succeeded=complete_scheduler_postconditions,
            terminalization=terminalization,
            workflow_identity=workflow_identity,
            resumed_node_ids=resumed_node_ids,
        )
    except (asyncio.CancelledError, Exception) as error:
        if deferred_display is None:
            await publish_failure_summary(
                partial(print_end_of_run_summary, context.console, display.logger),
                error,
            )
        raise
    display.branch_exports = branch_export_records
    if deferred_display is None:
        await run_owned_publication(display.display, context.console)


def terminalize_component_setup_failure(
    output: ArtifactStorePort,
    plan: PreflightExecutionPlan,
    warning_recorder: WorkflowWarningRecorder,
    terminalization: TerminalizationCoordinator,
    exc: Exception,
    observability_hub_cls: ObservabilityHubFactory | None,
) -> None:
    """Publish failed terminal views and commit after observer shutdown.

    Bind the summary logger and flush queued warnings. Publication and observer
    errors propagate; the caller retains responsibility for the setup exception,
    completion display, and lock release.
    """
    terminalize_run_setup(
        output,
        plan,
        warning_recorder,
        terminalization,
        "failed",
        str(exc),
        observability_hub_cls,
    )


@dataclass(frozen=True)
class _RunSetup:
    context: WorkflowRunContext
    snapshot: RuntimeConfigSnapshotBuildResult
    warning_recorder: WorkflowWarningRecorder
    no_live: bool
    which_fn: Callable[[str], str | None] | None
    observability_hub_cls: ObservabilityHubFactory | None

    def build_components(
        self, output: ArtifactStorePort, topology: WorkflowTopology
    ) -> RuntimeComponents:
        return build_components_for_run(
            context=self.context,
            snapshot_result=self.snapshot,
            workflow_topology=topology,
            artifact_store=output,
            no_live=self.no_live,
            warning_recorder=self.warning_recorder,
            which_fn=self.which_fn,
        )


async def _prepare_run_components(
    setup: _RunSetup,
    topology: WorkflowTopology,
    plan: PreflightExecutionPlan,
    resume: ResumePlan,
    terminalization: TerminalizationCoordinator,
    display: CompletionDisplay,
    cancellation: asyncio.CancelledError | None,
) -> tuple[PreflightExecutionPlan, RuntimeComponents]:
    """Use the latest restored plan for recovery even if later hydration fails."""
    output = terminalization.output
    try:
        if cancellation is not None:
            raise cancellation
        if resume.frontier is not None:
            plan, cancellation = await settle_run_publication(
                hydrate_expansions, resume.frontier, plan, output
            )
            topology = workflow_topology_from_plan(plan)
            if cancellation is not None:
                raise cancellation
            await run_owned_publication(
                hydrate_run_resume, setup.context, resume, plan, output
            )
        components = await run_owned_publication(
            setup.build_components, output, topology
        )
    except asyncio.CancelledError:
        await _terminalize_cancellation(
            output,
            plan,
            setup.warning_recorder,
            terminalization,
            setup.observability_hub_cls,
            display,
        )
        raise
    except Exception as exc:
        await run_owned_publication(
            terminalize_component_setup_failure,
            output,
            plan,
            setup.warning_recorder,
            terminalization,
            exc,
            setup.observability_hub_cls,
        )
        raise
    return plan, components


@dataclass
class _RunState:
    """Retain the materialized plan and publication receipts through cleanup."""

    context: WorkflowRunContext
    locations: RunArtifactLocations | None
    display: CompletionDisplay = field(default_factory=CompletionDisplay)
    plan: PreflightExecutionPlan | None = None
    output: ArtifactStorePort | None = None
    terminal_error: Exception | None = None
    caller_error: BaseException | None = field(default_factory=sys.exception)
    cleanup_confirmed: bool = False
    released: bool = False
    displayed: bool = False
    running_manifest_written: bool = False
    terminalization: TerminalizationCoordinator | None = None

    def record_plan(
        self, plan: PreflightExecutionPlan, output: ArtifactStorePort
    ) -> None:
        self.plan, self.output = plan, output
        if self.locations is not None:
            self.locations.plan = plan
            self.locations.stages_dir = output.stages_dir
            self.locations.results_dir = output.results_dir

    async def release(
        self,
        lock: SameContextLock,
        error: BaseException | None,
        duplicate: bool,
    ) -> None:
        terminal_complete = not self.running_manifest_written or (
            self.terminalization is not None and self.terminalization.committed
        )
        cleanup_error = find_exception(error, ProcessDrainError, self.caller_error)
        self.cleanup_confirmed = cleanup_error is None
        try:
            result, cancellation = await settle_run_publication(
                release_and_display_run,
                lock,
                terminal_complete,
                cleanup_error,
                self.locations,
                self.display,
                self.context.console,
            )
        except Exception as exc:
            if self.context.source.uses_memory:
                await run_owned_publication(
                    self.context.console.print,
                    f"Memory learning skipped: run release or result display failed: {exc}",
                    markup=False,
                )
            raise
        self.released, self.displayed = result
        if duplicate and not self.released:
            raise RuntimeError("Duplicate execution-lock release is unconfirmed.")
        if cancellation is not None:
            raise cancellation from error

    def completion(self) -> CompletedRun:
        logger = self.display.logger
        return CompletedRun(
            kind="executed"
            if self.plan is not None and logger is not None
            else "ineligible",
            project_root=self.context.project_root,
            state_dir=self.context.state_dir,
            plan=self.plan,
            stages_dir=self.output.stages_dir if self.output is not None else None,
            results_dir=self.output.results_dir if self.output is not None else None,
            outcome="failed" if self.terminal_error is not None else "succeeded",
            terminal_error=self.terminal_error,
            manifest_committed=self.terminalization is not None
            and self.terminalization.committed,
            cleanup_confirmed=self.cleanup_confirmed,
            lock_released=self.released,
            result_displayed=self.displayed,
            summary_path=logger.summary_path if logger is not None else None,
        )

    def publish_completion(self, defer_terminal_failure: bool) -> CompletedRun:
        completion = self.completion()
        participates = self.context.source.uses_memory
        if participates:
            completion = persist_memory_completion(completion)
        if self.terminal_error is None or defer_terminal_failure:
            return completion
        if participates:
            reason = (
                completion.learning_blocker or "the parent ended with a terminal error"
            )
            self.context.console.print(
                f"Memory learning skipped: {reason}.", markup=False
            )
        raise self.terminal_error


async def _execute_locked_plan(
    setup: _RunSetup,
    state: _RunState,
    lock: SameContextLock,
    preview: PreflightCompilationPreview,
    resume: ResumePlan,
    execute_workflow_impl: ExecuteWorkflowCallable,
) -> None:
    context = setup.context
    topology = workflow_topology_from_preview(preview)
    output = await run_owned_publication(
        allocate_run_output, context, setup.snapshot, setup.warning_recorder
    )
    await run_owned_publication(lock.update_run, output.run_id, output.run_key_name)
    plan = await materialize_run_plan(context, output, preview)
    state.record_plan(plan, output)
    _, cancellation = await settle_run_publication(
        write_initial_run_manifest, output, plan, context.source, resume
    )
    state.running_manifest_written = True
    state.terminalization = TerminalizationCoordinator(
        output=output,
        workflow_name=plan.workflow_name,
        terminal_recovery_recorder=lock,
    )
    plan, components = await _prepare_run_components(
        setup,
        topology,
        plan,
        resume,
        state.terminalization,
        state.display,
        cancellation,
    )
    await run_and_finalize_workflow(
        context,
        output,
        components,
        plan,
        preview.secret_context,
        execute_workflow_impl,
        setup.warning_recorder,
        setup.observability_hub_cls,
        workflow_identity=resume.workflow_identity,
        terminalization=state.terminalization,
        resumed_node_ids=resume.resumed_node_ids,
        deferred_display=state.display,
    )


async def execute_workflow_run(
    config: Config,
    source: PreflightWorkflowSource,
    force: bool,
    no_live: bool,
    console: Console,
    execute_workflow_impl: ExecuteWorkflowCallable = execute_workflow,
    observability_hub_cls: ObservabilityHubFactory | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    project_root: Path | None = None,
    state_dir: Path | None = None,
    runtime_variables: dict[str, str] | None = None,
    defer_terminal_failure: bool = False,
    artifact_locations: RunArtifactLocations | None = None,
    successful_lookup: SuccessfulRunLookup | None = None,
) -> CompletedRun:
    """Compile and execute a run, or return a dedupe result without allocation.

    Update artifact_locations after materialization and during lock release,
    including on interrupted runs. With defer_terminal_failure, return ordinary
    failures from the locked run in CompletedRun.terminal_error. Cancellation,
    errors before lock acquisition, and exceptions raised during release or
    display propagate. An unconfirmed release sets lock_released=False for an
    ordinary run and raises RuntimeError for a duplicate.
    """
    context = await run_blocking_work(
        partial(
            build_workflow_run_context, config, source, console, project_root, state_dir
        )
    )
    warnings = WorkflowWarningRecorder(workflow=context.workflow, console=console)
    snapshot, preview = await compile_run_preflight(
        context, no_live, which_fn, runtime_variables
    )
    assert preview.workflow_signature is not None
    identity = await run_blocking_work(
        partial(workflow_identity_for_source, context.source, context.project_root)
    )
    setup = _RunSetup(
        context, snapshot, warnings, no_live, which_fn, observability_hub_cls
    )
    state = _RunState(context, artifact_locations)
    active_error: BaseException | None = None
    duplicate = False
    lock, cancellation = await settle_run_publication(
        acquire_same_context_lock,
        context.state_dir,
        context.workflow.name,
        identity,
        preview.workflow_signature,
    )
    try:
        if cancellation is not None:
            raise cancellation
        resume = await run_owned_publication(
            prepare_run_resume, context, preview, force, successful_lookup
        )
        if resume.decision.kind == "skip":
            duplicate = True
            return CompletedRun(
                "dedupe",
                context.project_root,
                context.state_dir,
                matched_run=resume.decision.successful_run,
                matched_preview=preview if successful_lookup else None,
                lock_released=True,
            )
        await _execute_locked_plan(
            setup, state, lock, preview, resume, execute_workflow_impl
        )
    except BaseException as exc:
        active_error = exc
        if not isinstance(exc, Exception) or isinstance(exc, WorkflowCancelledByUser):
            raise
        state.terminal_error = exc
    finally:
        await state.release(lock, active_error, duplicate)
    return await run_owned_publication(state.publish_completion, defer_terminal_failure)

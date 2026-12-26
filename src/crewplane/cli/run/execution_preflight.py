"""Compile real-run preflight and publish diagnostics before execution."""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

import typer

from crewplane.architecture.errors import AdapterContractError
from crewplane.artifacts.memory.selections import MemoryExecutionPlanSizeError
from crewplane.bootstrap import build_runtime_config_snapshot
from crewplane.core.preflight.diagnostics import (
    PreflightDiagnostic,
    PreflightDiagnosticCode,
    PreflightDiagnosticPhase,
)
from crewplane.core.preflight.foreach.compilation import inventory_workflow

from .blocking_work import run_blocking_work
from .execution_helpers import (
    print_run_preflight_diagnostics,
    raise_for_workspace_runtime_error,
    raise_run_preflight_errors,
)
from .execution_publication import (
    raise_runtime_config_preflight_failure,
    run_owned_publication,
)
from .invoker_preflight import collect_invoker_availability_diagnostics
from .preflight import (
    compile_preview_async,
    materialize_preflight_success,
    print_preflight_diagnostics,
    uses_mock_invoker,
    write_preflight_diagnostics,
)
from .resume import require_filesystem_artifacts_backend

if TYPE_CHECKING:
    from collections.abc import Callable

    from crewplane.architecture.ports import ArtifactStorePort
    from crewplane.bootstrap import RuntimeConfigSnapshotBuildResult
    from crewplane.core.preflight import (
        PreflightCompilationPreview,
        PreflightExecutionPlan,
    )

    from .context import WorkflowRunContext


async def _build_snapshot(
    context: WorkflowRunContext, no_live: bool
) -> RuntimeConfigSnapshotBuildResult:
    try:
        return await run_blocking_work(
            partial(
                build_runtime_config_snapshot,
                config=context.config,
                console=context.console,
                no_live=no_live,
                project_root=context.project_root,
            )
        )
    except Exception as exc:
        return await run_owned_publication(
            raise_runtime_config_preflight_failure, context, exc
        )


async def compile_run_preflight(
    context: WorkflowRunContext,
    no_live: bool,
    which_fn: Callable[[str], str | None] | None,
    runtime_variables: dict[str, str] | None,
) -> tuple[RuntimeConfigSnapshotBuildResult, PreflightCompilationPreview]:
    """Convert snapshot failures and adapter contract errors to CLI diagnostics."""
    snapshot = await _build_snapshot(context, no_live)
    if uses_mock_invoker(context.config):
        await run_owned_publication(
            context.console.print,
            "Mock invoker active: no provider CLI commands will be started.",
        )
    try:
        diagnostics = await collect_invoker_availability_diagnostics(
            inventory_workflow(context.source),
            context.config,
            context.project_root,
            snapshot.invoker_options,
            which_fn,
        )
        require_filesystem_artifacts_backend(context.config)
        preview = await compile_preview_async(
            context=context,
            snapshot_result=snapshot,
            fingerprint_key_policy="persist_if_needed",
            invoker_diagnostics=diagnostics,
            workspace_real_execution=True,
            runtime_variables=runtime_variables,
        )
    except AdapterContractError as exc:
        return await run_owned_publication(
            raise_runtime_config_preflight_failure, context, exc
        )
    await run_owned_publication(_publish_diagnostics, context, snapshot, preview)
    return snapshot, preview


def _publish_diagnostics(
    context: WorkflowRunContext,
    snapshot: RuntimeConfigSnapshotBuildResult,
    preview: PreflightCompilationPreview,
) -> None:
    print_preflight_diagnostics(preview.diagnostics, context.console)
    if preview.has_errors() or preview.workflow_signature is None:
        raise_run_preflight_errors(context, snapshot, preview, context.workflow.name)
    raise_for_workspace_runtime_error(context, snapshot, context.config, preview)


async def materialize_run_plan(
    context: WorkflowRunContext,
    output: ArtifactStorePort,
    preview: PreflightCompilationPreview,
) -> PreflightExecutionPlan:
    """Publish the compiled plan or report an oversized memory plan before setup."""
    try:
        return await run_blocking_work(
            partial(
                materialize_preflight_success, output, preview, context.project_root
            )
        )
    except MemoryExecutionPlanSizeError as exc:
        diagnostic = PreflightDiagnostic(
            code=PreflightDiagnosticCode.PREFLIGHT_VALIDATION,
            phase=PreflightDiagnosticPhase.VALIDATION,
            message=str(exc),
        )
        diagnostics = [*preview.diagnostics, diagnostic]
        await run_owned_publication(
            write_preflight_diagnostics, output, diagnostics, context.workflow.name
        )
        await run_owned_publication(
            print_run_preflight_diagnostics, context, diagnostics
        )
        raise typer.Exit(code=1) from exc

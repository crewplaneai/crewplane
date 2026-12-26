from __future__ import annotations

import asyncio
from collections.abc import Collection
from typing import Never

import typer

from crewplane.architecture.ports import ArtifactStorePort
from crewplane.artifacts.run_history import RunHistoryRecord
from crewplane.bootstrap import RuntimeConfigSnapshotBuildResult
from crewplane.core.config import Config
from crewplane.core.preflight import (
    PreflightCompilationPreview,
    PreflightExecutionPlan,
)
from crewplane.core.preflight.diagnostics import (
    PreflightDiagnostic,
    PreflightDiagnosticCode,
    PreflightDiagnosticPhase,
)
from crewplane.core.preflight.source import PreflightWorkflowSource
from crewplane.core.preflight.workspace.observability import workspace_enabled
from crewplane.runtime.workspace.branch_export import (
    fulfill_branch_exports_from_history,
)

from .branch_export_output import print_branch_export_fulfillments
from .context import WorkflowRunContext
from .historical_summary import refresh_historical_run_summary
from .manifest import (
    build_run_manifest_from_plan,
    print_duplicate_context_message,
    write_running_run_manifest,
)
from .preflight import write_preflight_failure_artifacts
from .resume import ResumePlan, prepare_historical_plan


def raise_run_preflight_errors(
    context: WorkflowRunContext,
    snapshot_result: RuntimeConfigSnapshotBuildResult,
    preview: PreflightCompilationPreview,
    workflow_name: str,
) -> Never:
    write_preflight_failure_artifacts(
        context=context,
        snapshot_result=snapshot_result,
        diagnostics=preview.diagnostics,
        workflow_name=workflow_name,
    )
    print_run_preflight_diagnostics(context, preview.diagnostics)
    raise typer.Exit(code=1)


def raise_for_workspace_runtime_error(
    context: WorkflowRunContext,
    snapshot_result: RuntimeConfigSnapshotBuildResult,
    config: Config,
    preview: PreflightCompilationPreview,
) -> None:
    workspace_execution_error = workspace_real_execution_error(config, preview)
    if workspace_execution_error is None:
        return
    diagnostics = [
        PreflightDiagnostic(
            code=PreflightDiagnosticCode.WORKSPACE_RUNTIME,
            phase=PreflightDiagnosticPhase.WORKTREE_CONTRACT,
            message=workspace_execution_error,
        )
    ]
    write_preflight_failure_artifacts(
        context=context,
        snapshot_result=snapshot_result,
        diagnostics=diagnostics,
        workflow_name=context.workflow.name,
    )
    print_run_preflight_diagnostics(context, diagnostics)
    raise typer.Exit(code=1)


def print_run_preflight_diagnostics(
    context: WorkflowRunContext,
    diagnostics: list[PreflightDiagnostic],
) -> None:
    for diagnostic in diagnostics:
        if diagnostic.severity != "error":
            continue
        context.console.print(
            f"[red]Preflight {diagnostic.code}:[/] {diagnostic.message}"
        )
    if any(
        diagnostic.code == PreflightDiagnosticCode.PROVIDER_CLI
        for diagnostic in diagnostics
    ):
        context.console.print(
            "[yellow]Provider setup: docs/getting-started/provider-setup.md[/]"
        )


def handle_duplicate_skip(
    context: WorkflowRunContext,
    preview: PreflightCompilationPreview,
    resume_plan: ResumePlan,
) -> bool:
    if resume_plan.decision.kind != "skip":
        return False
    successful_run = resume_plan.decision.successful_run
    if successful_run is not None:
        fulfill_historical_branch_exports(context, preview, successful_run)
    if successful_run is not None and context.source.uses_memory:
        from crewplane.cli.memory.history import historical_report

        try:
            asyncio.run(
                historical_report(context.project_root, successful_run, context.console)
            )
        except (ValueError, OSError) as error:
            context.console.print(
                f"Historical learning report unavailable: {error}", markup=False
            )
    print_duplicate_context_message(
        context,
        successful_run.manifest.run_id if successful_run is not None else None,
    )
    return True


def workspace_real_execution_error(
    config: Config,
    preview: PreflightCompilationPreview,
) -> str | None:
    settings = config.settings
    if not settings.workspace.enabled:
        return None
    if not workspace_enabled(preview):
        return None
    if preview.workspace_source is None:
        return (
            "Workspace-enabled real execution requires a trusted "
            "blob_exact worktree source snapshot."
        )
    return None


def fulfill_historical_branch_exports(
    context: WorkflowRunContext,
    preview: PreflightCompilationPreview,
    source_run: RunHistoryRecord,
    eligible_node_ids: Collection[str] | None = None,
) -> None:
    try:
        plan = prepare_historical_plan(preview, source_run, context.project_root)
        branch_export_records = fulfill_branch_exports_from_history(
            plan,
            source_run,
            eligible_node_ids,
        )
    except Exception as exc:
        context.console.print(f"[red]Branch export failed:[/] {exc}")
        raise typer.Exit(code=1) from exc
    print_branch_export_fulfillments(branch_export_records, context.console)
    try:
        refresh_historical_run_summary(plan, source_run)
    except (ValueError, OSError) as error:
        context.console.print(
            f"Historical summary refresh failed: {error}", markup=False
        )


def write_initial_run_manifest(
    output: ArtifactStorePort,
    plan: PreflightExecutionPlan,
    source: PreflightWorkflowSource,
    resume_plan: ResumePlan,
) -> None:
    manifest = build_run_manifest_from_plan(
        plan=plan,
        source=source,
        workflow_identity=resume_plan.workflow_identity,
        resumed_nodes=(),
        resume_source_run_id=None,
        resume_source_run_key_name=None,
    )
    write_running_run_manifest(output, manifest)

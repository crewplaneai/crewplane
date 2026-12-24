from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from rich.console import Console

from crewplane.architecture.ports import ArtifactStorePort
from crewplane.artifacts.naming import build_run_key_name
from crewplane.core.config import Config
from crewplane.core.preflight.models import (
    PreflightCompilationPreview,
    PreflightExecutionPlan,
)
from crewplane.core.preflight.source import PreflightWorkflowSource
from crewplane.core.state_paths import (
    EXECUTION_STAGES_DIR_NAME,
    STATE_DIR_NAME,
    get_state_dir,
)
from crewplane.core.workflow.models import WorkflowPlan


@dataclass(frozen=True)
class WorkflowRunContext:
    config: Config
    source: PreflightWorkflowSource
    console: Console
    project_root: Path
    state_dir: Path

    @property
    def workflow(self) -> WorkflowPlan:
        return self.source.workflow


def build_workflow_run_context(
    config: Config,
    source: PreflightWorkflowSource,
    console: Console,
    project_root: Path | None = None,
    state_dir: Path | None = None,
) -> WorkflowRunContext:
    resolved_project_root = resolve_project_root(project_root)
    return WorkflowRunContext(
        config=config,
        source=source.with_memory_setting(config.settings.memory.enabled),
        console=console,
        project_root=resolved_project_root,
        state_dir=resolve_state_dir(resolved_project_root, state_dir),
    )


def preview_execution_plan(
    preview: PreflightCompilationPreview, project_root: Path, state_dir: Path
) -> PreflightExecutionPlan:
    """Project the regular run paths without allocating a run directory."""
    if preview.workflow_name is None:
        raise ValueError("Successful preview requires workflow identity.")
    created_at = datetime.now()
    run_id = created_at.strftime("%Y%m%d-%H%M%S")
    run_key_name = build_run_key_name(preview.workflow_name, run_id)
    stages_dir = state_dir / EXECUTION_STAGES_DIR_NAME / run_key_name
    return PreflightExecutionPlan.from_preview(
        preview=preview,
        run_id=run_id,
        run_key_name=run_key_name,
        project_root=project_root.as_posix(),
        context_root=stages_dir.as_posix(),
        manifest_root=(stages_dir / "manifests").as_posix(),
        created_at=created_at,
    )


def print_artifact_locations(
    workflow_name: str,
    output: ArtifactStorePort,
    console: Console,
) -> None:
    console.print(f"Workflow: {workflow_name}", style="dim")
    console.print(f"Run ID: {output.run_id}", style="dim")
    console.print(f"Artifact key: {output.run_key_name}", style="dim", soft_wrap=True)
    console.print(f"Stages: {output.stages_dir}", style="dim", soft_wrap=True)
    console.print(f"Results: {output.results_dir}", style="dim", soft_wrap=True)
    console.print(f"Logs: {output.logs_dir}", style="dim", soft_wrap=True)


def fallback_workflow_name(tasks_file: Path) -> str:
    name = tasks_file.stem
    if name.endswith(".task"):
        name = name[: -len(".task")]
    return name or "invalid-workflow"


def resolve_project_root(project_root: Path | None) -> Path:
    if project_root is not None:
        return project_root.resolve(strict=False)
    return Path.cwd()


def resolve_state_dir(project_root: Path, state_dir: Path | None) -> Path:
    if state_dir is not None:
        return state_dir.resolve(strict=False)
    if project_root != Path.cwd():
        return project_root / STATE_DIR_NAME
    return get_state_dir()

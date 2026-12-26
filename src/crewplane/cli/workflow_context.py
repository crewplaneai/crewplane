from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Never

import typer
from rich.console import Console
from rich.text import Text

from crewplane.core.config import Config, load_config
from crewplane.core.preflight import (
    PreflightCompilationPreview,
    load_workflow_source_for_preflight,
)
from crewplane.core.preflight.foreach.compilation import inventory_workflow
from crewplane.core.preflight.source import PreflightWorkflowSource
from crewplane.core.state_paths import STATE_DIR_NAME, project_root_from_config_path
from crewplane.core.workflow.validation.workspace import (
    validate_repeat_force_run_workspace,
)
from crewplane.runtime.agent.process.drain import unconfirmed_process_cleanup

from . import workflow_runner
from .paths import resolve_state_file, resolve_tasks_file


@dataclass(frozen=True)
class CliWorkflowPaths:
    tasks: Path
    config: Path
    project_root: Path
    state_dir: Path


@dataclass(frozen=True)
class CliWorkflowContext:
    paths: CliWorkflowPaths
    config: Config
    source: PreflightWorkflowSource


def resolve_cli_workflow_paths(
    tasks_file: Path | None,
    config_file: Path | None,
    console: Console,
) -> CliWorkflowPaths:
    config = resolve_state_file(
        config_file,
        "config.yml",
        "Run 'crewplane init' first.",
        console,
    )
    try:
        project_root = project_root_from_config_path(config)
    except (OSError, ValueError, RuntimeError) as exc:
        console.print(
            "[red]Error:[/]", Text(f"Cannot resolve project for {config}: {exc}")
        )
        raise typer.Exit(code=1) from exc
    tasks = resolve_tasks_file(
        tasks_file,
        "Run 'crewplane init' first.",
        console,
        project_root,
    )
    return CliWorkflowPaths(
        tasks=tasks,
        config=config,
        project_root=project_root,
        state_dir=project_root / STATE_DIR_NAME,
    )


def format_cli_workflow_paths(paths: CliWorkflowPaths) -> Text:
    def display(path: Path) -> str:
        return str(
            path.relative_to(paths.project_root)
            if path.is_relative_to(paths.project_root)
            else path
        )

    return Text(
        f"Crewplane project: {paths.project_root}\n"
        f"Config: {display(paths.config)}\n"
        f"Workflow: {display(paths.tasks)}"
    )


def load_cli_workflow_context(
    paths: CliWorkflowPaths,
    require_project_root: bool = False,
) -> CliWorkflowContext:
    config = load_config(paths.config)
    source = load_workflow_source_for_preflight(
        paths.tasks,
        project_root=paths.project_root,
        memory_enabled=config.settings.memory.enabled,
    )
    if require_project_root or source.workflow.repeat_force_run_count is not None:
        validate_repeat_force_run_workspace(inventory_workflow(source), config)
    return CliWorkflowContext(
        paths=paths,
        config=config,
        source=source,
    )


def compile_preview_for_context(
    context: CliWorkflowContext,
    no_live: bool,
    console: Console,
) -> PreflightCompilationPreview:
    preview = workflow_runner.compile_workflow_preview(
        config=context.config,
        source=context.source,
        console=console,
        no_live=no_live,
        workspace_real_execution=False,
        fingerprint_key_policy="read_only",
        project_root=context.paths.project_root,
        state_dir=context.paths.state_dir,
    )
    workflow_runner.raise_for_preflight_preview_errors(preview, console)
    return preview


def compile_validate_preview_for_context(
    context: CliWorkflowContext,
    console: Console,
) -> PreflightCompilationPreview:
    preview = workflow_runner.compile_workflow_preview(
        config=context.config,
        source=context.source,
        console=console,
        no_live=True,
        fingerprint_key_policy="read_only",
        project_root=context.paths.project_root,
        state_dir=context.paths.state_dir,
        check_cli_availability=True,
        workspace_real_execution=False,
    )
    workflow_runner.raise_for_preflight_preview_errors(preview, console)
    return preview


def raise_context_loading_failure(
    exc: Exception,
    console: Console,
    paths: CliWorkflowPaths | None = None,
    write_diagnostics: bool = False,
) -> Never:
    message = str(exc)
    cleanup_error = unconfirmed_process_cleanup(exc)
    if cleanup_error is not None:
        evidence = cleanup_error.evidence
        message = (
            f"{cleanup_error} (PID {evidence.pid}, "
            f"process group {evidence.process_group_id})"
        )
    if write_diagnostics and paths is not None:
        workflow_runner.write_early_preflight_failure_run(
            paths.tasks,
            message,
            project_root=paths.project_root,
            state_dir=paths.state_dir,
        )
    console.print("[red]✗[/] Invalid:", Text(message))
    raise typer.Exit(code=1) from exc

from __future__ import annotations

import asyncio
from contextvars import copy_context
from pathlib import Path
from typing import Protocol

from rich.console import Console

from crewplane.cli.memory.extraction import ExtractionCleanupError
from crewplane.cli.memory.learning import learn_from_run
from crewplane.cli.memory.rendering import print_literal
from crewplane.cli.workflow_context import (
    CliWorkflowContext,
    CliWorkflowPaths,
    load_cli_workflow_context,
    raise_context_loading_failure,
)
from crewplane.core.config import Config
from crewplane.core.preflight.source import PreflightWorkflowSource
from crewplane.runtime.agent.process.drain import unconfirmed_process_cleanup

from .completion import CompletedRun
from .observability import WorkflowCancelledByUser


class WorkflowPass(Protocol):
    """Execute one pass through the CLI-owned run lifecycle."""

    async def __call__(
        self,
        config: Config,
        source: PreflightWorkflowSource,
        project_root: Path,
        state_dir: Path,
        force: bool,
        no_live: bool,
        console: Console,
    ) -> CompletedRun:
        """Return the pass outcome and its lifecycle guarantees.

        Finish owned finalization, cleanup, lock-release, and display work
        before returning; report the guarantees achieved in CompletedRun.
        Return deferred parent failures in terminal_error so eligible learning
        can finish. Let cancellation and non-deferred errors propagate.
        """
        ...


async def execute_passes(
    context: CliWorkflowContext,
    force: bool,
    no_live: bool,
    console: Console,
    execute_pass: WorkflowPass,
) -> None:
    """Finish each run's learning and reporting before planning the next pass."""
    paths = context.paths
    repeat_count = context.source.workflow.repeat_force_run_count
    effective_force = force or repeat_count is not None
    for pass_index in range(repeat_count or 1):
        if repeat_count is not None:
            console.print(f"Run {pass_index + 1} of {repeat_count} (fresh)")
        if pass_index:
            context = await _reload_pass_context(paths, console)
        completion = await execute_pass(
            context.config,
            context.source,
            project_root=paths.project_root,
            state_dir=paths.state_dir,
            force=effective_force,
            no_live=no_live,
            console=console,
        )
        try:
            if context.source.uses_memory:
                await learn_from_run(context.config, completion, console, paths.config)
        except (ExtractionCleanupError, WorkflowCancelledByUser):
            raise
        except Exception as error:
            if unconfirmed_process_cleanup(error) is not None:
                raise
            print_literal(
                console,
                "Project memory reporting failed separately. The recorded parent result is unchanged.",
            )
        if completion.terminal_error is not None:
            raise completion.terminal_error


async def _reload_pass_context(
    paths: CliWorkflowPaths, console: Console
) -> CliWorkflowContext:
    """Own the reload and its diagnostics until I/O settles, even on cancellation."""
    worker = asyncio.get_running_loop().run_in_executor(
        None, copy_context().run, _load_pass_context, paths, console
    )
    cancellation: asyncio.CancelledError | None = None
    while not worker.done():
        try:
            await asyncio.wait((worker,))
        except asyncio.CancelledError as exc:
            cancellation = cancellation or exc
    try:
        context = worker.result()
    except BaseException as exc:
        if cancellation is not None:
            raise cancellation from exc
        raise
    if cancellation is not None:
        raise cancellation
    return context


def _load_pass_context(paths: CliWorkflowPaths, console: Console) -> CliWorkflowContext:
    try:
        return load_cli_workflow_context(paths, require_project_root=True)
    except Exception as exc:
        raise_context_loading_failure(exc, console, paths=paths, write_diagnostics=True)

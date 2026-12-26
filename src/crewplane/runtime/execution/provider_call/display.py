from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from crewplane.architecture.contracts import (
    AgentInvoker,
    ConsoleMessageSink,
    InvocationContext,
)
from crewplane.architecture.contracts.invocation_failures import InvocationFailureError
from crewplane.core.config import AgentConfig
from crewplane.core.workflow.keywords import ProviderRole
from crewplane.runtime.agent.failures import (
    build_adapter_invocation_failure_error,
)
from crewplane.runtime.agent.process.drain import unconfirmed_process_cleanup

from ..activity.console import execution_console, progress_context, should_print_console
from ..activity.telemetry import ExecutionTelemetry


@dataclass(frozen=True)
class ProviderCallDisplay:
    telemetry: ExecutionTelemetry | None
    progress_description: str | None = None
    show_console_summary: bool = True


def print_provider_start(
    display: ProviderCallDisplay,
    role_label: ProviderRole,
    task_id: str,
    provider_name: str,
    model: str | None,
) -> None:
    if not display.show_console_summary or not should_print_console(display.telemetry):
        return
    model_label = model if model is not None else "provider default"
    console = execution_console(display.telemetry)
    console.print(
        f"Running {role_label}: [bold]{task_id}[/] with model [cyan]{model_label}[/]"
    )
    console.print(f"[dim]→ starting {provider_name}[/]")


def print_provider_finish(
    display: ProviderCallDisplay,
    task_id: str,
    output_file: Path,
) -> None:
    if not display.show_console_summary or not should_print_console(display.telemetry):
        return
    execution_console(display.telemetry).print(
        f"[green]✓[/] {task_id} → {output_file.name}"
    )


def provider_console_message_sink(
    display: ProviderCallDisplay,
) -> ConsoleMessageSink | None:
    if not should_print_console(display.telemetry):
        return None
    return execution_console(display.telemetry).print


async def invoke_with_display(
    display: ProviderCallDisplay,
    invoker: AgentInvoker,
    agent_config: AgentConfig,
    model: str | None,
    prompt: str,
    output_file: Path,
    cwd: Path,
    log_file: Path | None,
    invocation_context: InvocationContext,
) -> None:
    invoke = _build_invoke_callback(
        invoker,
        agent_config,
        model,
        prompt,
        output_file,
        cwd,
        log_file,
        invocation_context,
    )
    if display.progress_description is None:
        await invoke()
        return

    with progress_context(
        display.progress_description,
        selected_console=execution_console(display.telemetry),
        enabled=should_print_console(display.telemetry),
    ):
        await invoke()


def _build_invoke_callback(
    invoker: AgentInvoker,
    agent_config: AgentConfig,
    model: str | None,
    prompt: str,
    output_file: Path,
    cwd: Path,
    log_file: Path | None,
    invocation_context: InvocationContext,
) -> Callable[[], Awaitable[None]]:
    async def invoke() -> None:
        try:
            await invoker.invoke(
                agent_config,
                model,
                prompt,
                output_file,
                cwd,
                log_file,
                invocation_context=invocation_context,
            )
        except RuntimeError as exc:
            cleanup_error = unconfirmed_process_cleanup(exc)
            if cleanup_error is not None:
                if cleanup_error is exc:
                    raise
                raise cleanup_error from None
            if isinstance(exc, InvocationFailureError):
                raise
            raise build_adapter_invocation_failure_error(str(exc), log_file) from exc

    return invoke

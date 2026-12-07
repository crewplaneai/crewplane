from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from inspect import isawaitable
from typing import Protocol

from rich.console import Console

from crewplane.architecture.contracts import AgentInvoker, LogLevel
from crewplane.architecture.ports import ArtifactStorePort
from crewplane.architecture.ports.runtime import RuntimeComponents
from crewplane.core.preflight import PreflightExecutionPlan
from crewplane.core.preflight.secrets import SecretContext
from crewplane.core.workflow.models import WorkflowPlan
from crewplane.observability import (
    ObservabilityHub,
    PersistentRunLogger,
    RunResult,
)
from crewplane.observability.events import (
    EventSink,
    ExecutionEvent,
    runtime_log_event,
)
from crewplane.observability.observer import Observer
from crewplane.observability.persistent import render_run_summary_terminal
from crewplane.observability.types import WorkflowTopology
from crewplane.runtime.agent.process.drain import unconfirmed_process_cleanup

from .best_effort_thread import run_best_effort_thread
from .execution_publication import settle_run_publication
from .terminalization import (
    TerminalizationCommitter,
    commit_terminalization_with_retry,
)

UI_STOP_POLL_INTERVAL_SECONDS = 0.1
EXTERNAL_CANCEL_REASON = "external_cancellation"
UI_STOP_CANCEL_REASON = "ui_stop_requested"
WORKFLOW_CANCELLED_MESSAGE = "Workflow cancelled by live dashboard quit request."
WARNING_RECORD_TIMEOUT_SECONDS = 0.1


class WorkflowCancelledByUser(RuntimeError):
    """Raised when a live UI requests workflow cancellation."""


class ExecuteWorkflowCallable(Protocol):
    async def __call__(
        self,
        plan: PreflightExecutionPlan,
        output: ArtifactStorePort,
        invoker: AgentInvoker,
        secret_context: SecretContext,
        event_sink: EventSink | None = None,
        run_id: str | None = None,
        suppress_progress_output: bool = False,
        workflow_identity: str | None = None,
        resumed_node_ids: tuple[str, ...] = (),
    ) -> PreflightExecutionPlan: ...


@dataclass
class WorkflowWarningRecorder:
    workflow: WorkflowPlan
    console: Console
    queued_warnings: list[str] = field(default_factory=list)
    run_id: str | None = None
    persistent_logger: PersistentRunLogger | None = None

    def bind_run_id(self, run_id: str) -> None:
        self.run_id = run_id

    def bind_logger(self, persistent_logger: PersistentRunLogger) -> None:
        self.persistent_logger = persistent_logger

    def sink(self, message: str) -> None:
        self.console.print(f"[yellow]WARN[/] {message}")
        if not self._can_write_to_logger():
            self.queued_warnings.append(message)
            return
        self._record_warning(message)

    def flush_queued(self) -> None:
        if not self._can_write_to_logger():
            return
        while self.queued_warnings:
            self._record_warning(self.queued_warnings.pop(0))

    def warning_event(self, message: str) -> ExecutionEvent:
        if self.run_id is None:
            raise RuntimeError("Run ID unavailable while recording workflow warning.")
        return runtime_log_event(
            workflow_name=self.workflow.name,
            run_id=self.run_id,
            level=LogLevel.WARNING,
            message=message,
            operation="runtime_warning",
        )

    def _can_write_to_logger(self) -> bool:
        return (
            self.persistent_logger is not None
            and self.run_id is not None
            and self.persistent_logger.started
        )

    def _record_warning(self, message: str) -> None:
        if self.persistent_logger is None:
            return

        def record_warning_event() -> None:
            if self.persistent_logger is not None:
                self.persistent_logger.record_event(self.warning_event(message))

        result = run_best_effort_thread(
            record_warning_event,
            name="crewplane-warning-persist",
            timeout_seconds=WARNING_RECORD_TIMEOUT_SECONDS,
        )
        if result.start_error is not None:
            self.console.print(
                "[yellow]WARN[/] persistent run logging unavailable while recording "
                f"workflow warning: {result.start_error}"
            )
            return
        if result.timed_out:
            self.console.print(
                "[yellow]WARN[/] persistent run logging timed out while recording "
                "workflow warning."
            )
            return
        if result.operation_error is not None:
            self.console.print(
                "[yellow]WARN[/] persistent run logging failed while recording "
                f"workflow warning: {result.operation_error}"
            )


class ObservabilityHubInstance(Protocol):
    @property
    def active_observer_count(self) -> int: ...

    @property
    def stop_requested(self) -> bool: ...

    def __enter__(self) -> ObservabilityHubInstance: ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object,
    ) -> bool | None: ...

    def emit(self, event: ExecutionEvent) -> None: ...

    def set_terminal_result(self, result: RunResult) -> None: ...


class TerminalizationCoordinatorProtocol(TerminalizationCommitter, Protocol):
    def acknowledge_observer_shutdown(self) -> None: ...


class ObservabilityHubFactory(Protocol):
    def __call__(
        self,
        workflow_topology: WorkflowTopology,
        run_id: str,
        observers: list[Observer],
        refresh_per_second: int = 4,
        warning_sink: Callable[[str], None] | None = None,
    ) -> ObservabilityHubInstance: ...


def observer_is_active(
    hub: ObservabilityHubInstance,
    observer: Observer,
    observer_count: int = 0,
) -> bool:
    checker = getattr(hub, "observer_is_active", None)
    if callable(checker):
        return bool(checker(observer))
    return observer_count > 0 and hub.active_observer_count > 1


async def wait_for_stop_request(hub: ObservabilityHubInstance) -> None:
    while not hub.stop_requested:
        await asyncio.sleep(UI_STOP_POLL_INTERVAL_SECONDS)


async def await_workflow_or_stop_request[ResultT](
    workflow_call: Coroutine[object, object, ResultT],
    hub: ObservabilityHubInstance,
) -> ResultT:
    workflow_task = asyncio.create_task(workflow_call)
    stop_task = asyncio.create_task(wait_for_stop_request(hub))
    try:
        done, _ = await asyncio.wait(
            {workflow_task, stop_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if stop_task in done and not workflow_task.done():
            workflow_task.cancel()
            try:
                await workflow_task
            except asyncio.CancelledError as exc:
                raise WorkflowCancelledByUser(WORKFLOW_CANCELLED_MESSAGE) from exc
            raise WorkflowCancelledByUser(WORKFLOW_CANCELLED_MESSAGE)
        return await workflow_task
    except asyncio.CancelledError as cancellation:
        if not workflow_task.done():
            workflow_task.cancel()
        try:
            await workflow_task
        except BaseException as exc:
            cleanup_error = unconfirmed_process_cleanup(exc)
            if cleanup_error is not None:
                cancellation.__cause__ = cleanup_error
            elif exc is not cancellation and cancellation.__cause__ is None:
                cancellation.__cause__ = exc
        raise
    finally:
        stop_task.cancel()
        await asyncio.gather(stop_task, return_exceptions=True)


async def call_execute_workflow(
    execute_workflow_impl: ExecuteWorkflowCallable,
    plan: PreflightExecutionPlan,
    output: ArtifactStorePort,
    invoker: AgentInvoker,
    secret_context: SecretContext,
    event_sink: EventSink | None = None,
    run_id: str | None = None,
    suppress_progress_output: bool = False,
    workflow_identity: str | None = None,
    resumed_node_ids: tuple[str, ...] = (),
) -> PreflightExecutionPlan:
    return await execute_workflow_impl(
        plan,
        output,
        invoker=invoker,
        secret_context=secret_context,
        event_sink=event_sink,
        run_id=run_id,
        suppress_progress_output=suppress_progress_output,
        workflow_identity=workflow_identity,
        resumed_node_ids=resumed_node_ids,
    )


def print_end_of_run_summary(
    console: Console,
    persistent_logger: PersistentRunLogger | None,
) -> None:
    if persistent_logger is None:
        return
    summary = persistent_logger.last_summary
    if summary is None:
        return
    console.print("")
    console.print(
        render_run_summary_terminal(summary, console), markup=False, highlight=False
    )


def _resolve_observability_hub(
    observability_hub_cls: ObservabilityHubFactory | None,
) -> ObservabilityHubFactory:
    if observability_hub_cls is not None:
        return observability_hub_cls
    return ObservabilityHub


def _is_live_dashboard_available(
    hub: ObservabilityHubInstance,
    components: RuntimeComponents,
) -> bool:
    if not components.observers:
        return False
    return any(
        observer_is_active(
            hub,
            observer,
            observer_count=len(components.observers),
        )
        for observer in components.observers
    )


def _selected_progress_mode(
    components: RuntimeComponents,
    has_live_dashboard: bool,
) -> bool:
    return (
        False
        if (components.observers and not has_live_dashboard)
        else components.suppress_progress_output
    )


def _terminal_error_after_publication(
    error: BaseException, cancellation: asyncio.CancelledError | None
) -> BaseException:
    if cancellation is None:
        return error
    cancellation.__cause__ = error
    return cancellation


async def _execute_observed_workflow(
    execute_workflow_impl: ExecuteWorkflowCallable,
    plan: PreflightExecutionPlan,
    output: ArtifactStorePort,
    components: RuntimeComponents,
    secret_context: SecretContext,
    hub: ObservabilityHubInstance,
    workflow_identity: str | None,
    resumed_node_ids: tuple[str, ...],
    suppress_progress_output: bool,
    terminalization: TerminalizationCoordinatorProtocol,
) -> PreflightExecutionPlan | BaseException:
    try:
        return await await_workflow_or_stop_request(
            call_execute_workflow(
                execute_workflow_impl,
                plan,
                output,
                invoker=components.base_invoker,
                secret_context=secret_context,
                event_sink=hub.emit,
                run_id=output.run_id,
                suppress_progress_output=suppress_progress_output,
                workflow_identity=workflow_identity,
                resumed_node_ids=resumed_node_ids,
            ),
            hub,
        )
    except asyncio.CancelledError as exc:
        await settle_run_publication(
            commit_terminalization_with_retry,
            terminalization,
            hub,
            "cancelled",
            EXTERNAL_CANCEL_REASON,
        )
        return exc
    except WorkflowCancelledByUser as exc:
        _, cancellation = await settle_run_publication(
            commit_terminalization_with_retry,
            terminalization,
            hub,
            "cancelled",
            UI_STOP_CANCEL_REASON,
        )
        return _terminal_error_after_publication(exc, cancellation)
    except Exception as exc:
        _, cancellation = await settle_run_publication(
            commit_terminalization_with_retry,
            terminalization,
            hub,
            "failed",
            str(exc),
        )
        return _terminal_error_after_publication(exc, cancellation)


async def _run_scheduler_post_hook(
    plan: PreflightExecutionPlan,
    on_scheduler_succeeded: Callable[[PreflightExecutionPlan], Awaitable[None] | None],
    terminalization: TerminalizationCoordinatorProtocol,
    hub: ObservabilityHubInstance,
) -> BaseException | None:
    try:
        completion = on_scheduler_succeeded(plan)
        if isawaitable(completion):
            await completion
    except asyncio.CancelledError as exc:
        await settle_run_publication(
            commit_terminalization_with_retry,
            terminalization,
            hub,
            "cancelled",
            EXTERNAL_CANCEL_REASON,
        )
        return exc
    except Exception as exc:
        _, cancellation = await settle_run_publication(
            commit_terminalization_with_retry,
            terminalization,
            hub,
            "failed",
            str(exc),
        )
        return _terminal_error_after_publication(exc, cancellation)

    _, cancellation = await settle_run_publication(
        commit_terminalization_with_retry,
        terminalization,
        hub,
        "succeeded",
    )
    return cancellation


def _handle_shutdown(
    shutdown_error: BaseException,
    terminal_error: BaseException | None,
) -> None:
    if terminal_error is not None:
        raise shutdown_error from terminal_error
    raise shutdown_error


async def execute_workflow_with_observability(
    components: RuntimeComponents,
    workflow_topology: WorkflowTopology,
    plan: PreflightExecutionPlan,
    secret_context: SecretContext,
    output: ArtifactStorePort,
    execute_workflow_impl: ExecuteWorkflowCallable,
    persistent_logger: PersistentRunLogger,
    warning_recorder: WorkflowWarningRecorder,
    observability_hub_cls: ObservabilityHubFactory | None,
    on_scheduler_succeeded: Callable[[PreflightExecutionPlan], Awaitable[None] | None],
    terminalization: TerminalizationCoordinatorProtocol,
    workflow_identity: str | None = None,
    resumed_node_ids: tuple[str, ...] = (),
) -> None:
    observability_hub_factory = _resolve_observability_hub(observability_hub_cls)
    terminal_error: BaseException | None = None
    try:
        with observability_hub_factory(
            workflow_topology=workflow_topology,
            run_id=output.run_id,
            observers=[persistent_logger, *components.observers],
            refresh_per_second=0,
            warning_sink=warning_recorder.sink,
        ) as hub:
            warning_recorder.flush_queued()
            has_live_dashboard = _is_live_dashboard_available(hub, components)
            if components.observers and not has_live_dashboard:
                warning_recorder.sink(
                    "live dashboard unavailable; continuing without live dashboard."
                )
            selected_suppress_progress_output = (
                warning_recorder.console.quiet
                or _selected_progress_mode(components, has_live_dashboard)
            )
            completion = await _execute_observed_workflow(
                execute_workflow_impl=execute_workflow_impl,
                plan=plan,
                output=output,
                components=components,
                secret_context=secret_context,
                hub=hub,
                workflow_identity=workflow_identity,
                resumed_node_ids=resumed_node_ids,
                suppress_progress_output=selected_suppress_progress_output,
                terminalization=terminalization,
            )
            if isinstance(completion, BaseException):
                terminal_error = completion
            else:
                terminal_error = await _run_scheduler_post_hook(
                    completion,
                    on_scheduler_succeeded,
                    terminalization,
                    hub,
                )
    except BaseException as shutdown_error:
        _handle_shutdown(shutdown_error, terminal_error)

    _, cancellation = await settle_run_publication(
        terminalization.acknowledge_observer_shutdown
    )
    if terminal_error is not None:
        raise _terminal_error_after_publication(terminal_error, cancellation)
    if cancellation is not None:
        raise cancellation

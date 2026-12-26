from __future__ import annotations

import asyncio
import io
from collections.abc import Callable
from pathlib import Path
from threading import Event
from unittest.mock import AsyncMock, Mock

import pytest
from rich.console import Console

from crewplane.architecture.contracts import (
    TERMINAL_WORKFLOW_EVENT_TYPES,
    EventType,
    ObserverCapabilities,
)
from crewplane.architecture.ports.runtime import RuntimeComponents
from crewplane.artifacts.manager import OutputManager
from crewplane.cli.run import execution as execution_module
from crewplane.cli.run import execution_publication
from crewplane.cli.run.completion import CompletionDisplay
from crewplane.cli.run.context import WorkflowRunContext
from crewplane.cli.run.observability import (
    WorkflowCancelledByUser,
    WorkflowWarningRecorder,
)
from crewplane.cli.run.terminalization import (
    TerminalizationCoordinator,
)
from crewplane.cli.run.topology import workflow_topology_from_plan
from crewplane.core.config import Config
from crewplane.core.execution_state import RunManifest, TerminalRunStatus
from crewplane.core.preflight.secrets import SecretContext
from crewplane.core.preflight.source import PreflightWorkflowSource
from crewplane.core.workflow.models import WorkflowPlan
from crewplane.observability import ObservabilityHub
from crewplane.observability.events import read_event_log
from crewplane.observability.persistent import PersistentRunLogger
from crewplane.observability.types import RunResult
from crewplane.runtime.agent.process.drain import (
    ProcessDrainError,
    ProcessDrainEvidence,
)
from crewplane.runtime.exception_chain import find_exception
from crewplane.version import SCHEMA_VERSION
from scripts.validation_policy import load_policy
from tests.helpers.resume import (
    make_plan,
    make_run_manifest,
)


@pytest.mark.parametrize("defer_display", [False, True])
@pytest.mark.parametrize(
    "error_type", [asyncio.CancelledError, WorkflowCancelledByUser, RuntimeError]
)
def test_execution_failure_preserves_error_and_summary_ownership(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    defer_display: bool,
    error_type: type[BaseException],
) -> None:
    plan = make_plan()
    output = OutputManager("Workflow", base_dir=tmp_path, template_base_dir=tmp_path)
    console = Console(file=io.StringIO(), force_terminal=False)
    context = WorkflowRunContext(
        config=Config(version=SCHEMA_VERSION, agents={}),
        source=PreflightWorkflowSource.from_workflow(
            WorkflowPlan(name=plan.workflow_name, nodes=[])
        ),
        console=console,
        project_root=tmp_path,
        state_dir=tmp_path,
    )
    components = RuntimeComponents(output, object(), (), False)
    error = error_type("execution interrupted")
    observed_execution = AsyncMock(side_effect=error)

    def check_summary_thread(console: Console, logger: PersistentRunLogger) -> None:  # noqa: ARG001 - Match the summary printer's console and logger.
        with pytest.raises(RuntimeError, match="no running event loop"):
            asyncio.get_running_loop()

    summary = Mock(side_effect=check_summary_thread)
    monkeypatch.setattr(
        execution_module, "execute_workflow_with_observability", observed_execution
    )
    monkeypatch.setattr(execution_module, "print_end_of_run_summary", summary)
    display = CompletionDisplay() if defer_display else None
    terminalization = TerminalizationCoordinator(output, plan.workflow_name)
    warnings = WorkflowWarningRecorder(context.workflow, console)

    with pytest.raises(error_type) as raised:
        asyncio.run(
            execution_module.run_and_finalize_workflow(
                context,
                output,
                components,
                plan,
                SecretContext(),
                AsyncMock(),
                warnings,
                None,
                ".crewplane/workflows/workflow.task.md",
                terminalization,
                deferred_display=display,
            )
        )

    assert raised.value is error
    assert terminalization.summary_logger is warnings.persistent_logger
    assert terminalization.summary_logger is not None
    if display is None:
        summary.assert_called_once_with(console, terminalization.summary_logger)
    else:
        summary.assert_not_called()
        assert display.logger is terminalization.summary_logger
        assert display.branch_exports == ()


@pytest.mark.race
@pytest.mark.parametrize("printer_fails", [False, True])
@pytest.mark.parametrize(
    ("error_type", "has_cause", "implicit_cleanup"),
    [
        (asyncio.CancelledError, False, False),
        (asyncio.CancelledError, True, False),
        (asyncio.CancelledError, False, True),
        (asyncio.CancelledError, True, True),
        (RuntimeError, False, False),
    ],
)
def test_cancellation_during_failure_summary_preserves_first_cancellation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error_type: type[BaseException],
    printer_fails: bool,
    has_cause: bool,
    implicit_cleanup: bool,
) -> None:
    plan = make_plan()
    output = OutputManager("Workflow", base_dir=tmp_path, template_base_dir=tmp_path)
    context = WorkflowRunContext(
        Config(version=SCHEMA_VERSION, agents={}),
        PreflightWorkflowSource.from_workflow(
            WorkflowPlan(name=plan.workflow_name, nodes=[])
        ),
        Console(quiet=True),
        tmp_path,
        tmp_path,
    )
    original = error_type("execution interrupted")
    prior_cause = RuntimeError("cleanup failed") if has_cause else None
    if prior_cause is not None:
        original.__cause__ = prior_cause
    cleanup = ProcessDrainError(
        ProcessDrainEvidence(123, None, True, False), "tree cleanup unresolved"
    )
    if implicit_cleanup:
        original.__context__ = cleanup
    printer_error = OSError("summary failed")
    monkeypatch.setattr(
        execution_module,
        "execute_workflow_with_observability",
        AsyncMock(side_effect=original),
    )
    timeouts = load_policy().timeouts

    async def check() -> None:
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = Event()
        finished = Event()

        def print_summary(console: Console, logger: PersistentRunLogger) -> None:
            assert console is context.console
            assert logger is warnings.persistent_logger
            loop.call_soon_threadsafe(started.set)
            assert release.wait(timeouts.scenario_seconds)
            finished.set()
            if printer_fails:
                raise printer_error

        monkeypatch.setattr(execution_module, "print_end_of_run_summary", print_summary)
        warnings = WorkflowWarningRecorder(context.workflow, context.console)
        task = asyncio.create_task(
            execution_module.run_and_finalize_workflow(
                context,
                output,
                RuntimeComponents(output, object(), (), False),
                plan,
                SecretContext(),
                AsyncMock(),
                warnings,
                None,
                ".crewplane/workflows/workflow.task.md",
                TerminalizationCoordinator(output, plan.workflow_name),
            )
        )
        try:
            await asyncio.wait_for(started.wait(), timeouts.readiness_seconds)
            task.cancel("during summary")
            await asyncio.sleep(0)
            assert not task.done()
            release.set()
            with pytest.raises(asyncio.CancelledError) as raised:
                await asyncio.wait_for(task, timeouts.scenario_seconds)
            assert finished.is_set()
            if isinstance(original, asyncio.CancelledError):
                assert raised.value is original
            else:
                assert raised.value.args == ("during summary",)
            if prior_cause is not None:
                assert raised.value.__cause__ is prior_cause
            elif printer_fails:
                assert raised.value.__cause__ is printer_error
            if printer_fails:
                assert find_exception(raised.value, OSError) is printer_error
            if implicit_cleanup:
                assert find_exception(raised.value, ProcessDrainError) is cleanup
        finally:
            release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(check())


@pytest.mark.parametrize("defer_display", [False, True])
@pytest.mark.parametrize("publication_fails", [False, True])
def test_logger_cancellation_retains_replacement_summary_logger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    defer_display: bool,
    publication_fails: bool,
) -> None:
    plan = make_plan()
    output = OutputManager("Workflow", base_dir=tmp_path, template_base_dir=tmp_path)
    output.write_run_manifest(
        make_run_manifest(output.run_id, output.run_key_name, status="running")
    )
    console = Console(file=io.StringIO(), force_terminal=False)
    context = WorkflowRunContext(
        config=Config(version=SCHEMA_VERSION, agents={}),
        source=PreflightWorkflowSource.from_workflow(
            WorkflowPlan(name=plan.workflow_name, nodes=[])
        ),
        console=console,
        project_root=tmp_path,
        state_dir=tmp_path,
    )
    initial_logger = PersistentRunLogger(output)
    replacement_logger = PersistentRunLogger(output)
    cancellation = asyncio.CancelledError("logger allocation cancelled")
    publication_error = OSError("cancelled outcome publication failed")

    async def settle_publication(
        operation: Callable[..., object], *args: object
    ) -> tuple[object, asyncio.CancelledError | None]:
        if operation is PersistentRunLogger:
            return initial_logger, cancellation
        return await execution_publication.settle_run_publication(operation, *args)

    monkeypatch.setattr(execution_module, "settle_run_publication", settle_publication)
    monkeypatch.setattr(
        execution_publication,
        "PersistentRunLogger",
        Mock(return_value=replacement_logger),
    )
    if publication_fails:
        monkeypatch.setattr(
            execution_publication,
            "commit_terminalization_with_retry",
            Mock(side_effect=publication_error),
        )
    summary = Mock()
    observed_execution = AsyncMock()
    monkeypatch.setattr(execution_module, "print_end_of_run_summary", summary)
    monkeypatch.setattr(
        execution_module, "execute_workflow_with_observability", observed_execution
    )
    terminalization = TerminalizationCoordinator(output, plan.workflow_name)
    warnings = WorkflowWarningRecorder(context.workflow, console)
    display = CompletionDisplay() if defer_display else None
    expected_error = publication_error if publication_fails else cancellation

    with pytest.raises(type(expected_error)) as raised:
        asyncio.run(
            execution_module.run_and_finalize_workflow(
                context,
                output,
                RuntimeComponents(output, object(), (), False),
                plan,
                SecretContext(),
                AsyncMock(),
                warnings,
                None,
                ".crewplane/workflows/workflow.task.md",
                terminalization,
                deferred_display=display,
            )
        )

    assert raised.value is expected_error
    assert (
        terminalization.summary_logger
        is warnings.persistent_logger
        is replacement_logger
    )
    assert terminalization.committed is not publication_fails
    observed_execution.assert_not_awaited()
    if display is None:
        summary.assert_called_once_with(console, replacement_logger)
    else:
        summary.assert_not_called()
        assert display.logger is replacement_logger
        assert display.branch_exports == ()


class _RequiredStopFailureObserver:
    capabilities = ObserverCapabilities(required=True)

    @property
    def stop_requested(self) -> bool:
        return False

    def start(self, context: object) -> None:
        del context

    def on_snapshot(self, event: object, snapshot: object) -> None:
        del event, snapshot

    def stop(self, result: object) -> None:
        del result
        raise RuntimeError("required observer stop failed")


class _RecordingTerminalRecovery:
    def __init__(self) -> None:
        self.calls: list[tuple[str, TerminalRunStatus, str | None]] = []

    def record_terminal_recovery(
        self,
        phase: str,
        status: TerminalRunStatus,
        reason: str | None,
    ) -> None:
        self.calls.append((phase, status, reason))


class _FailingSelectedOutcomeRecovery:
    def record_terminal_recovery(
        self,
        phase: str,
        status: TerminalRunStatus,
        reason: str | None,
    ) -> None:
        del status, reason
        if phase == "outcome_selected":
            raise OSError("selected outcome publication failed")


def test_selected_outcome_is_persisted_before_terminal_views(tmp_path: Path) -> None:
    output = OutputManager("Workflow", base_dir=tmp_path, template_base_dir=tmp_path)
    output.write_run_manifest(
        make_run_manifest(output.run_id, output.run_key_name, status="running")
    )
    coordinator = TerminalizationCoordinator(
        output,
        "Workflow",
        terminal_recovery_recorder=_FailingSelectedOutcomeRecovery(),
    )
    logger = PersistentRunLogger(output)
    coordinator.bind_summary_logger(logger)

    with (
        pytest.raises(OSError, match="selected outcome publication failed"),
        ObservabilityHub(
            workflow_topology=workflow_topology_from_plan(make_plan()),
            run_id=output.run_id,
            observers=[logger],
            refresh_per_second=0,
        ) as hub,
    ):
        coordinator.commit(hub, "succeeded")

    assert coordinator.event_published is False
    assert coordinator.result_published is False
    assert coordinator.summary_published is False


@pytest.mark.parametrize("status", ["succeeded", "failed", "cancelled"])
def test_manifest_publication_failure_leaves_running_commit_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: TerminalRunStatus,
) -> None:
    output = OutputManager("Workflow", base_dir=tmp_path, template_base_dir=tmp_path)
    output.write_run_manifest(
        make_run_manifest(output.run_id, output.run_key_name, status="running")
    )
    terminal_recovery = _RecordingTerminalRecovery()
    coordinator = TerminalizationCoordinator(
        output,
        "Workflow",
        terminal_recovery_recorder=terminal_recovery,
    )
    logger = PersistentRunLogger(output)
    coordinator.bind_summary_logger(logger)

    def fail_manifest_publication(*args: object, **kwargs: object) -> Path:
        del args, kwargs
        raise OSError("manifest publication failed")

    monkeypatch.setattr(
        output,
        "update_run_manifest_status",
        fail_manifest_publication,
    )

    with ObservabilityHub(
        workflow_topology=workflow_topology_from_plan(make_plan()),
        run_id=output.run_id,
        observers=[logger],
        refresh_per_second=0,
    ) as hub:
        coordinator.commit(hub, status)
        coordinator.commit(hub, status)

    expected_reason = {
        "succeeded": None,
        "failed": "Workflow execution failed.",
        "cancelled": "Workflow execution was cancelled.",
    }[status]
    assert terminal_recovery.calls == [
        ("outcome_selected", status, expected_reason),
        ("terminal_views_published", status, expected_reason),
    ]
    with pytest.raises(OSError, match="manifest publication failed"):
        coordinator.acknowledge_observer_shutdown()

    assert terminal_recovery.calls == [
        ("outcome_selected", status, expected_reason),
        ("terminal_views_published", status, expected_reason),
        ("observer_shutdown_complete", status, expected_reason),
    ]
    assert coordinator.recovery_phase == "observer_shutdown_complete"
    assert coordinator.manifest_published is False
    assert coordinator.event_published is True
    assert coordinator.result_published is True
    assert coordinator.summary_published is True
    assert coordinator.committed is False
    manifest = RunManifest.model_validate_json(
        (output.stages_dir / "manifests" / "run.json").read_text(encoding="utf-8")
    )
    assert manifest.status == "running"


def test_manifest_publication_retries_once_after_observer_shutdown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = OutputManager("Workflow", base_dir=tmp_path, template_base_dir=tmp_path)
    output.write_run_manifest(
        make_run_manifest(output.run_id, output.run_key_name, status="running")
    )
    logger = PersistentRunLogger(output)
    coordinator = TerminalizationCoordinator(output, "Workflow")
    coordinator.bind_summary_logger(logger)
    original_update = output.update_run_manifest_status
    manifest_attempts = 0

    def fail_once(
        status: TerminalRunStatus,
        completed_at: str,
        failure_message: str | None = None,
        cancel_reason: str | None = None,
    ) -> Path:
        nonlocal manifest_attempts
        manifest_attempts += 1
        if manifest_attempts == 1:
            raise OSError("transient manifest publication failure")
        return original_update(
            status=status,
            completed_at=completed_at,
            failure_message=failure_message,
            cancel_reason=cancel_reason,
        )

    monkeypatch.setattr(output, "update_run_manifest_status", fail_once)

    with ObservabilityHub(
        workflow_topology=workflow_topology_from_plan(make_plan()),
        run_id=output.run_id,
        observers=[logger],
        refresh_per_second=0,
    ) as hub:
        coordinator.commit(hub, "succeeded")

    coordinator.acknowledge_observer_shutdown()

    manifest = RunManifest.model_validate_json(
        (output.stages_dir / "manifests" / "run.json").read_text(encoding="utf-8")
    )
    assert manifest_attempts == 2
    assert manifest.status == "succeeded"
    assert coordinator.manifest_published is True
    assert coordinator.committed is True


def test_post_manifest_failure_is_retryable_without_duplicate_terminal_event(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = OutputManager("Workflow", base_dir=tmp_path, template_base_dir=tmp_path)
    output.write_run_manifest(
        make_run_manifest(output.run_id, output.run_key_name, status="running")
    )
    logger = PersistentRunLogger(output)
    coordinator = TerminalizationCoordinator(output, "Workflow")
    coordinator.bind_summary_logger(logger)
    original_refresh = logger.refresh_summary
    refresh_calls = 0

    def fail_once(result: RunResult) -> object:
        nonlocal refresh_calls
        refresh_calls += 1
        if refresh_calls == 1:
            raise OSError("summary publication failed")
        return original_refresh(result)

    monkeypatch.setattr(logger, "refresh_summary", fail_once)

    with ObservabilityHub(
        workflow_topology=workflow_topology_from_plan(make_plan()),
        run_id=output.run_id,
        observers=[logger],
        refresh_per_second=0,
    ) as hub:
        with pytest.raises(OSError, match="summary publication failed"):
            coordinator.commit(hub, "succeeded")

        assert coordinator.manifest_published is False
        assert coordinator.event_published is True
        assert coordinator.result_published is True
        assert coordinator.summary_published is False
        assert coordinator.committed is False
        coordinator.commit(hub, "succeeded")

    assert coordinator.committed is False
    coordinator.acknowledge_observer_shutdown()
    assert coordinator.manifest_published is True
    assert coordinator.committed is True
    terminal_events = [
        event
        for event in read_event_log(output.get_run_event_log_path())
        if event.event_type == EventType.WORKFLOW_FINISHED
    ]
    assert len(terminal_events) == 1


def test_branch_export_failure_preserves_failed_run_finalization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = make_plan()
    console = Console(file=io.StringIO(), force_terminal=False, color_system=None)
    output = OutputManager("Workflow", base_dir=tmp_path, template_base_dir=tmp_path)
    context = WorkflowRunContext(
        config=Config(version=SCHEMA_VERSION, agents={}),
        source=PreflightWorkflowSource.from_workflow(
            WorkflowPlan(name=plan.workflow_name, nodes=[]),
        ),
        console=console,
        project_root=tmp_path,
        state_dir=tmp_path / ".crewplane",
    )
    components = RuntimeComponents(
        artifact_store=output,
        base_invoker=object(),
        observers=(),
        suppress_progress_output=False,
    )
    warning_recorder = WorkflowWarningRecorder(
        workflow=context.workflow,
        console=console,
    )
    export_error = RuntimeError("branch export failed")
    output.write_run_manifest(
        make_run_manifest(output.run_id, output.run_key_name, status="running")
    )
    terminalization = TerminalizationCoordinator(
        output=output,
        workflow_name=plan.workflow_name,
    )

    async def complete_execution(
        *args: object,  # noqa: ARG001 - Required by execution test double.
        **kwargs: object,  # noqa: ARG001 - Required by execution test double.
    ) -> None:
        return None

    def fail_branch_export(
        plan_arg: object,  # noqa: ARG001 - Required by branch-export test double.
        output_arg: object,  # noqa: ARG001 - Required by branch-export test double.
        resumed_node_ids: tuple[str, ...],  # noqa: ARG001 - Test double contract.
    ) -> tuple[Path, ...]:
        raise export_error

    monkeypatch.setattr(
        execution_module,
        "fulfill_branch_exports",
        fail_branch_export,
    )

    with pytest.raises(RuntimeError, match="branch export failed") as raised:
        asyncio.run(
            execution_module.run_and_finalize_workflow(
                context=context,
                output=output,
                components=components,
                plan=plan,
                secret_context=SecretContext(),
                execute_workflow_impl=complete_execution,
                warning_recorder=warning_recorder,
                observability_hub_cls=None,
                workflow_identity=".crewplane/workflows/workflow.task.md",
                terminalization=terminalization,
            )
        )

    assert raised.value is export_error
    assert terminalization.committed is True
    manifest = RunManifest.model_validate_json(
        (output.stages_dir / "manifests" / "run.json").read_text(encoding="utf-8")
    )
    assert manifest.status == "failed"
    assert manifest.failure_message == "branch export failed"
    terminal_events = [
        event
        for event in read_event_log(output.get_run_event_log_path())
        if event.event_type in TERMINAL_WORKFLOW_EVENT_TYPES
    ]
    assert [event.event_type for event in terminal_events] == [
        EventType.WORKFLOW_FAILED
    ]
    assert "- Status: failed" in output.get_run_summary_path().read_text(
        encoding="utf-8"
    )


def test_required_observer_stop_failure_prevents_terminal_commit(
    tmp_path: Path,
) -> None:
    plan = make_plan()
    console = Console(file=io.StringIO(), force_terminal=False, color_system=None)
    output = OutputManager("Workflow", base_dir=tmp_path, template_base_dir=tmp_path)
    context = WorkflowRunContext(
        config=Config(version=SCHEMA_VERSION, agents={}),
        source=PreflightWorkflowSource.from_workflow(
            WorkflowPlan(name=plan.workflow_name, nodes=[]),
        ),
        console=console,
        project_root=tmp_path,
        state_dir=tmp_path / ".crewplane",
    )
    components = RuntimeComponents(
        artifact_store=output,
        base_invoker=object(),
        observers=(_RequiredStopFailureObserver(),),
        suppress_progress_output=False,
    )
    warning_recorder = WorkflowWarningRecorder(
        workflow=context.workflow,
        console=console,
    )
    output.write_run_manifest(
        make_run_manifest(output.run_id, output.run_key_name, status="running")
    )
    terminalization = TerminalizationCoordinator(
        output=output,
        workflow_name=plan.workflow_name,
    )

    async def complete_execution(
        *args: object,  # noqa: ARG001 - Required by execution test double.
        **kwargs: object,  # noqa: ARG001 - Required by execution test double.
    ) -> None:
        return None

    with pytest.raises(RuntimeError, match="required observer stop failed"):
        asyncio.run(
            execution_module.run_and_finalize_workflow(
                context=context,
                output=output,
                components=components,
                plan=plan,
                secret_context=SecretContext(),
                execute_workflow_impl=complete_execution,
                warning_recorder=warning_recorder,
                observability_hub_cls=None,
                workflow_identity=".crewplane/workflows/workflow.task.md",
                terminalization=terminalization,
            )
        )

    assert terminalization.manifest_published is False
    assert terminalization.event_published is True
    assert terminalization.result_published is True
    assert terminalization.summary_published is True
    assert terminalization.committed is False
    manifest = RunManifest.model_validate_json(
        (output.stages_dir / "manifests" / "run.json").read_text(encoding="utf-8")
    )
    assert manifest.status == "running"

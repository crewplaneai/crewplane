from __future__ import annotations

import asyncio
import io
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from rich.console import Console

from crewplane.architecture.contracts import EventType
from crewplane.bootstrap.container import build_runtime_components
from crewplane.core.config import Config, load_config
from crewplane.core.prompt_segments import PromptSegmentRole
from crewplane.core.workflow.keywords import ProviderRole
from crewplane.core.workflow.loading import load_tasks_with_sources
from crewplane.core.workflow.models import (
    PromptSegment,
    ProviderSpec,
    WorkflowNode,
    WorkflowPlan,
)
from crewplane.core.workflow.validation import validate_workflow_plan
from crewplane.observability.runtime import ObservabilityHub
from crewplane.observability.tmux.compact import TmuxCompactRuntime
from crewplane.observability.tmux.inspect_snapshot import (
    read_inspect_snapshot,
    read_snapshot,
    write_inspect_snapshot,
)
from crewplane.observability.tmux.refresh import RefreshOutcome
from crewplane.observability.tmux.selection_control import (
    SelectionControlState,
    move_selection,
    read_selection_control,
    write_selection_control,
)
from crewplane.observability.tmux.snapshot_types import SNAPSHOT_SCHEMA_VERSION
from crewplane.observability.types import RunContext, RunResult
from crewplane.runtime.execution.workflow import execute_workflow
from crewplane.version import SCHEMA_VERSION
from tests.helpers.observability import topology_from_workflow
from tests.helpers.platforms import requires_tmux_support
from tests.integration.compiled_plan_helpers import compile_plan_for_components
from tests.integration.observability.cases import VisualizationCase
from tests.integration.observability.tmux_fakes import SimulatedTmuxRuntime

CONFIG_TEMPLATE_PATH = Path(__file__).with_name("fixtures") / "config.yml"
FAKE_TMUX_BIND_ARG_THRESHOLD = 800
FAKE_TMUX_OBSERVER_START_TIMEOUT_SECONDS = 30.0


def provider(name: str, role: ProviderRole = ProviderRole.EXECUTOR) -> ProviderSpec:
    return ProviderSpec(provider=name, role=role)


def write_workflow(path: Path, lines: list[str]) -> None:
    path.write_text("\n".join(lines), encoding="utf-8")


def build_compact_linear_workflow(case_root: Path) -> WorkflowPlan:  # noqa: ARG001 - Required by visualization case builder signature.
    return WorkflowPlan(
        name="compact.linear",
        nodes=[
            WorkflowNode(
                id="design.discovery",
                mode="parallel",
                prompt_segments=[
                    PromptSegment(role=PromptSegmentRole.SHARED, content="Discover")
                ],
                providers=[provider("claude")],
            ),
            WorkflowNode(
                id="design.iteration",
                mode="sequential",
                prompt_segments=[
                    PromptSegment(role=PromptSegmentRole.SHARED, content="Iterate")
                ],
                needs=["design.discovery"],
                providers=[provider("codex", role=ProviderRole.EXECUTOR)],
            ),
        ],
    )


def build_compact_namespaced_workflow(tmp_path: Path) -> WorkflowPlan:
    module_path = tmp_path / "module.task.md"
    workflow_path = tmp_path / "root.task.md"

    write_workflow(
        module_path,
        [
            "---",
            f'schema_version: "{SCHEMA_VERSION}"',
            "name: Auth Module",
            "nodes:",
            "  - id: plan",
            "    mode: sequential",
            "    providers: [alpha]",
            "---",
            "",
            "## plan",
            "",
            "Build auth module.",
        ],
    )
    write_workflow(
        workflow_path,
        [
            "---",
            f'schema_version: "{SCHEMA_VERSION}"',
            "name: Root",
            "imports:",
            "  - path: module.task.md",
            "    as: auth",
            "nodes:",
            "  - id: summary.final",
            "    mode: sequential",
            "    needs: [auth.plan]",
            "    providers: [alpha]",
            "---",
            "",
            "## summary.final",
            "",
            "Summarize {{auth.plan.output}}.",
        ],
    )
    return validate_workflow_plan(
        load_tasks_with_sources(workflow_path, project_root=tmp_path).workflow
    )


def ordered_node_ids(snapshot) -> list[str]:  # type: ignore[no-untyped-def]
    node_ids: list[str] = []
    seen: set[str] = set()
    for wave in snapshot.layout.waves:
        for node_id in wave:
            if node_id in seen:
                continue
            seen.add(node_id)
            node_ids.append(node_id)
    extras = sorted(
        (node_id for node_id in snapshot.state.nodes if node_id not in seen),
        key=snapshot.state.node_order.__getitem__,
    )
    node_ids.extend(extras)
    return node_ids


def render_compact_runtime_dashboard(run_result) -> tuple[str, str]:  # type: ignore[no-untyped-def]
    runtime = SimulatedTmuxRuntime()
    with runtime.running(
        RunContext(
            workflow_topology=topology_from_workflow(run_result.workflow),
            run_id="compact-runtime",
            refresh_per_second=0,
        )
    ):
        node_index = ordered_node_ids(run_result.selected_snapshot).index(
            run_result.selected_node_id
        )
        write_selection_control(
            runtime.runtime_files,
            SelectionControlState(
                selected_index=node_index,
                selection_generation=1,
                updated_at=0.0,
            ),
        )
        runtime.on_snapshot(None, run_result.selected_snapshot)
        runtime.refresh_once()
        left_text = runtime.runtime_files.left_content.read_text(encoding="utf-8")
        right_text = runtime.runtime_files.right_content.read_text(encoding="utf-8")
        return left_text, right_text


def test_auto_closing_stop_clears_runtime_file_state(
    request: pytest.FixtureRequest,
) -> None:
    runtime = SimulatedTmuxRuntime(auto_close_session=True)
    request.addfinalizer(runtime.close)
    runtime.start(
        RunContext(
            workflow_topology=topology_from_workflow(
                build_compact_linear_workflow(Path("."))
            ),
            run_id="compact-runtime-stop",
            refresh_per_second=0,
        )
    )

    runtime.stop(RunResult(status="succeeded"))

    assert runtime.lifecycle.session is None
    assert runtime.lifecycle.last_session is not None
    assert not runtime.lifecycle.last_session.runtime_lease.root.exists()


def test_non_auto_closing_stop_preserves_runtime_file_state(
    request: pytest.FixtureRequest,
) -> None:
    runtime = SimulatedTmuxRuntime(auto_close_session=False)
    request.addfinalizer(runtime.close)
    runtime.start(
        RunContext(
            workflow_topology=topology_from_workflow(
                build_compact_linear_workflow(Path("."))
            ),
            run_id="compact-runtime-keep",
            refresh_per_second=0,
        )
    )
    left_content_path = runtime.runtime_files.left_content

    try:
        runtime.stop(RunResult(status="succeeded"))

        preserved_path = runtime.runtime_files.left_content
        assert preserved_path == left_content_path
        assert preserved_path.exists()
    finally:
        runtime.cleanup_preserved_runtime()


def test_pane_width_uses_reported_tmux_width(request: pytest.FixtureRequest) -> None:
    runtime = SimulatedTmuxRuntime(auto_close_session=False)
    request.addfinalizer(runtime.close)
    runtime.left_pane_width = 10
    runtime.start(
        RunContext(
            workflow_topology=topology_from_workflow(
                build_compact_linear_workflow(Path("."))
            ),
            run_id="compact-runtime-width",
            refresh_per_second=0,
        )
    )
    refresh_thread = runtime.runtime._refresh_thread

    try:
        assert (
            runtime.client.pane_dimension(
                runtime.session.targets.left_pane_id,
                "#{pane_width}",
                80,
            )[0]
            == 10
        )
    finally:
        runtime.stop(RunResult(status="succeeded"))
        runtime.cleanup_preserved_runtime()

    assert refresh_thread is not None
    assert not refresh_thread.is_alive()


def test_failed_start_cleans_up_partial_runtime_state(
    request: pytest.FixtureRequest,
) -> None:
    runtime = SimulatedTmuxRuntime(auto_close_session=False)
    request.addfinalizer(runtime.close)
    runtime.lifecycle.attach_failure = RuntimeError("attach failed")

    with pytest.raises(RuntimeError, match="attach failed"):
        runtime.start(
            RunContext(
                workflow_topology=topology_from_workflow(
                    build_compact_linear_workflow(Path("."))
                ),
                run_id="compact-runtime-start-fail",
                refresh_per_second=0,
            )
        )

    assert runtime.lifecycle.session is None
    assert runtime.lifecycle.last_session is not None
    assert not runtime.lifecycle.last_session.runtime_lease.root.exists()
    assert any(args[:2] == ["kill-session", "-t"] for args, _, _ in runtime.calls)
    assert any(
        args[:2] == ["kill-session", "-t"] and socket_name is not None
        for (args, _, _), socket_name in zip(
            runtime.calls, runtime.call_sockets, strict=False
        )
    )


def test_failed_start_cleanup_resets_state_even_if_tmux_rollback_fails(
    request: pytest.FixtureRequest,
) -> None:
    warnings: list[str] = []
    runtime = SimulatedTmuxRuntime(
        auto_close_session=False,
        warning_sink=warnings.append,
    )
    request.addfinalizer(runtime.close)
    runtime.lifecycle.attach_failure = RuntimeError("attach failed")
    runtime.client.fail_kill_session = True

    with pytest.raises(RuntimeError, match="attach failed"):
        runtime.start(
            RunContext(
                workflow_topology=topology_from_workflow(
                    build_compact_linear_workflow(Path("."))
                ),
                run_id="compact-runtime-rollback-fail",
                refresh_per_second=0,
            )
        )

    assert runtime.lifecycle.session is None
    assert runtime.lifecycle.last_session is not None
    assert not runtime.lifecycle.last_session.runtime_lease.root.exists()
    assert warnings == ["tmux compact rollback failed: rollback failed"]


def load_integration_config(project_root: Path, tmux_executable: Path) -> Config:
    with CONFIG_TEMPLATE_PATH.open(encoding="utf-8") as handle:
        data = yaml.safe_load(handle)
    if not isinstance(data, dict):
        raise AssertionError(
            f"Config fixture must deserialize to a mapping: {CONFIG_TEMPLATE_PATH}"
        )
    if data["settings"]["integrations"]["ui"]["implementation"] != "tmux":  # type: ignore[index]
        raise AssertionError("Observability integration config must enable tmux UI.")

    ui_options = data["settings"]["integrations"]["ui"]["options"]  # type: ignore[index]
    if not isinstance(ui_options, dict):
        raise AssertionError("Config fixture tmux ui options must be a mapping.")
    ui_options["tmux_executable"] = str(tmux_executable)

    config_path = project_root / ".crewplane" / "config.yml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return load_config(config_path)


def write_fake_tmux_executable(path: Path) -> None:
    fixture = Path(__file__).with_name("fixtures") / "fake_tmux.py"
    shutil.copyfile(fixture, path)
    path.chmod(0o755)


def read_fake_tmux_commands(log_path: Path) -> list[list[str]]:
    return [
        json.loads(line)
        for line in log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


COMPACT_RUNTIME_CASES = [
    pytest.param(
        VisualizationCase(
            case_id="compact-linear-dashboard",
            build_workflow=build_compact_linear_workflow,
            snapshot_event_type=EventType.WORKFLOW_FINISHED,
            selected_node_id="design.iteration",
            expected_left_fragments=(
                "DAG Summary",
                "▸● design.iteration",
                "design.discovery",
                "│",
            ),
            expected_right_fragments=(
                "Node Output: design.iteration",
                "codex/executor/codex_executor_0 (round1) [succeeded]",
                "mock: source=echo output_mode=echo",
                "node_id=design.iteration task_id=codex_executor_0",
            ),
        ),
        id="compact-linear-dashboard",
    ),
    pytest.param(
        VisualizationCase(
            case_id="compact-namespaced-dashboard",
            build_workflow=build_compact_namespaced_workflow,
            snapshot_event_type=EventType.WORKFLOW_FINISHED,
            selected_node_id="auth.plan",
            expected_left_fragments=("DAG Summary", "▸● auth.plan", "summary.final"),
            expected_right_fragments=(
                "Node Output: auth.plan",
                "alpha/executor/alpha_executor_0 (round1) [succeeded]",
                "mock: source=echo output_mode=echo",
                "node_id=auth.plan task_id=alpha_executor_0",
            ),
        ),
        id="compact-namespaced-dashboard",
    ),
]


@pytest.mark.parametrize("case_data", COMPACT_RUNTIME_CASES)
def test_compact_runtime_renders_real_execution_snapshots(
    tmp_path: Path,
    run_visualization_case,
    case_data: VisualizationCase,
) -> None:
    run_result = run_visualization_case(tmp_path, case_data)
    left_text, right_text = render_compact_runtime_dashboard(run_result)

    for fragment in case_data.expected_left_fragments:
        assert fragment in left_text
    for fragment in case_data.expected_right_fragments:
        assert fragment in right_text


def test_compact_runtime_dashboard_help_mentions_log_inspect_mode(
    tmp_path: Path,
    run_visualization_case,
) -> None:
    case_data = VisualizationCase(
        case_id="compact-linear-help-text",
        build_workflow=build_compact_linear_workflow,
        snapshot_event_type=EventType.WORKFLOW_FINISHED,
        selected_node_id="design.iteration",
        expected_left_fragments=(),
        expected_right_fragments=(),
    )

    run_result = run_visualization_case(tmp_path, case_data)
    left_text, _ = render_compact_runtime_dashboard(run_result)

    assert "[Enter] inspect" in left_text
    assert "[r] raw inspect" in left_text


def test_selected_snapshot_producer_round_trips_through_both_readers(
    tmp_path: Path,
    run_visualization_case,
) -> None:
    case_data = VisualizationCase(
        case_id="compact-selected-snapshot-contract",
        build_workflow=build_compact_linear_workflow,
        snapshot_event_type=EventType.NODE_STARTED,
        snapshot_node_id="design.iteration",
        selected_node_id="design.iteration",
    )
    run_result = run_visualization_case(tmp_path, case_data)
    runtime = SimulatedTmuxRuntime()
    with runtime.running(
        RunContext(
            workflow_topology=topology_from_workflow(run_result.workflow),
            run_id="compact-selected-snapshot-contract",
            refresh_per_second=0,
        )
    ):
        runtime.on_snapshot(None, run_result.selected_snapshot)
        runtime.refresh_once()
        runtime_files = runtime.runtime_files

        snapshot = read_snapshot(runtime_files.selected_invocation)
        assert snapshot is not None
        assert snapshot["schema_version"] == SNAPSHOT_SCHEMA_VERSION
        assert snapshot["resolved_selected_index"] == 1
        assert snapshot == json.loads(
            runtime_files.selected_invocation.read_text("utf-8")
        )
        inspect = write_inspect_snapshot(runtime_files, snapshot, "raw")
        assert read_inspect_snapshot(runtime_files.inspect_invocation) == inspect

        move_selection(runtime_files, "down")

        assert read_selection_control(runtime_files).selected_index == 0


def test_compact_runtime_inspect_mode_preserves_right_pane_and_updates_title(
    tmp_path: Path,
    run_visualization_case,
) -> None:
    case_data = VisualizationCase(
        case_id="compact-linear-inspect-mode",
        build_workflow=build_compact_linear_workflow,
        snapshot_event_type=EventType.WORKFLOW_FINISHED,
        selected_node_id="design.iteration",
        expected_left_fragments=(),
        expected_right_fragments=(),
    )

    run_result = run_visualization_case(tmp_path, case_data)
    runtime = SimulatedTmuxRuntime()
    with runtime.running(
        RunContext(
            workflow_topology=topology_from_workflow(run_result.workflow),
            run_id="compact-runtime-inspect",
            refresh_per_second=0,
        )
    ):
        node_index = ordered_node_ids(run_result.selected_snapshot).index(
            run_result.selected_node_id
        )
        write_selection_control(
            runtime.runtime_files,
            SelectionControlState(
                selected_index=node_index,
                selection_generation=1,
                updated_at=0.0,
            ),
        )
        runtime.on_snapshot(None, run_result.selected_snapshot)
        runtime.refresh_once()

        runtime.calls.clear()
        runtime.runtime_files.mode.write_text("inspect", encoding="utf-8")
        selected = read_snapshot(runtime.runtime_files.selected_invocation)
        assert selected is not None
        write_inspect_snapshot(runtime.runtime_files, selected, "raw")
        runtime.runtime_files.right_content.write_text(
            "inspection-active", encoding="utf-8"
        )
        runtime.refresh_once()

        left_text = runtime.runtime_files.left_content.read_text(encoding="utf-8")
        right_text = runtime.runtime_files.right_content.read_text(encoding="utf-8")
        pane_title_writes = [
            args
            for args, _, _ in runtime.calls
            if len(args) >= 6
            and args[:3] == ["set-option", "-p", "-t"]
            and args[4] == "@crewplane_title"
        ]

        assert "[Log Inspect] [r] raw  [f] formatted  [Esc] return" in left_text
        assert right_text == "inspection-active"
        assert any(
            args[5] == f"Node Log: {run_result.selected_node_id} (raw)"
            for args in pane_title_writes
        )


@requires_tmux_support
def test_compact_runtime_live_tmux_startup_uses_short_script_backed_bindings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "crewplane.observability.runtime.OBSERVER_START_TIMEOUT_SECONDS",
        FAKE_TMUX_OBSERVER_START_TIMEOUT_SECONDS,
    )
    workflow = build_compact_linear_workflow(tmp_path)
    fake_tmux_path = tmp_path / "fake-tmux"
    fake_tmux_log_path = tmp_path / "fake-tmux-log.jsonl"
    write_fake_tmux_executable(fake_tmux_path)

    config = load_integration_config(tmp_path, fake_tmux_path)
    warnings: list[str] = []
    components = build_runtime_components(
        config=config,
        workflow_topology=topology_from_workflow(workflow),
        state_dir=tmp_path / ".crewplane",
        project_root=tmp_path,
        console=Console(
            file=io.StringIO(),
            force_terminal=True,
            color_system=None,
            width=120,
        ),
        no_live=False,
        warning_sink=warnings.append,
        which_fn=lambda executable: (
            executable if executable == str(fake_tmux_path) else None
        ),
    )

    assert len(components.observers) == 1
    observer = components.observers[0]
    assert isinstance(observer, TmuxCompactRuntime)
    # Each fake tmux command starts Python. Drive one refresh synchronously so
    # a slow refresh under coverage cannot outlive the fixture environment.
    refresh_once = observer.refresh_once
    monkeypatch.setattr(observer, "refresh_once", lambda: RefreshOutcome())

    monkeypatch.setenv("FAKE_TMUX_LOG", fake_tmux_log_path.as_posix())
    monkeypatch.setenv(
        "FAKE_TMUX_BIND_ARG_THRESHOLD",
        str(FAKE_TMUX_BIND_ARG_THRESHOLD),
    )
    try:
        with ObservabilityHub(
            workflow_topology=topology_from_workflow(workflow),
            run_id=components.artifact_store.run_id,
            observers=components.observers,
            refresh_per_second=0,
            warning_sink=warnings.append,
        ) as hub:
            assert hub.active_observer_count == 1, warnings
            plan, secret_context = compile_plan_for_components(
                config=config,
                workflow=workflow,
                components=components,
                project_root=tmp_path,
            )
            asyncio.run(
                execute_workflow(
                    plan=plan,
                    output=components.artifact_store,
                    invoker=components.base_invoker,
                    secret_context=secret_context,
                    event_sink=hub.emit,
                    run_id=components.artifact_store.run_id,
                    suppress_progress_output=True,
                )
            )
            assert refresh_once().stop_reason is None
    finally:
        monkeypatch.delenv("FAKE_TMUX_LOG", raising=False)
        monkeypatch.delenv("FAKE_TMUX_BIND_ARG_THRESHOLD", raising=False)

    assert not warnings

    recorded_commands = read_fake_tmux_commands(fake_tmux_log_path)
    assert recorded_commands[-1][0] == "kill-session"
    bind_key_commands = [
        command for command in recorded_commands if command and command[0] == "bind-key"
    ]
    assert bind_key_commands
    assert all(
        max(len(arg) for arg in command) <= FAKE_TMUX_BIND_ARG_THRESHOLD
        for command in bind_key_commands
    )
    bind_key_args = [arg for command in bind_key_commands for arg in command]
    assert any(
        "crewplane.observability.tmux.inspect_control" in arg and "--view auto" in arg
        for arg in bind_key_args
    )
    assert any(
        "crewplane.observability.tmux.inspect_control" in arg and "--view raw" in arg
        for arg in bind_key_args
    )
    assert any(
        "crewplane.observability.tmux.inspect_control" in arg
        and "--view formatted" in arg
        for arg in bind_key_args
    )
    assert any("inspect-exit.sh" in arg for arg in bind_key_args)
    assert not any(
        'respawn-pane -k -t "$right_pane" tail -n +1 -F "$log_path"' in arg
        for arg in bind_key_args
    )


@pytest.mark.parametrize("boundary", ["start", "body"])
def test_runtime_scope_cleans_acquired_resources_after_failure(
    monkeypatch, boundary
) -> None:
    runtime = SimulatedTmuxRuntime()
    start = runtime.start
    threads = []

    def start_then_fail(context):
        start(context)
        threads.append(runtime.runtime._refresh_thread)
        if boundary == "start":
            raise RuntimeError("injected setup failure")

    monkeypatch.setattr(runtime, "start", start_then_fail)
    context = RunContext(
        workflow_topology=topology_from_workflow(
            build_compact_linear_workflow(Path("."))
        ),
        run_id="owned-failure",
        refresh_per_second=0,
    )
    with pytest.raises(RuntimeError, match="injected"), runtime.running(context):
        raise RuntimeError("injected body failure")
    assert threads and all(
        thread is not None and not thread.is_alive() for thread in threads
    )
    assert not runtime.session.runtime_lease.root.exists()


@pytest.mark.parametrize(
    ("args", "stdout"),
    [
        (
            [
                "new-session",
                "-d",
                "-P",
                "-F",
                "#{pane_id}",
                "-s",
                "session",
                "-n",
                "dashboard",
                "render",
            ],
            "%10\n",
        ),
        (
            [
                "split-window",
                "-d",
                "-h",
                "-p",
                "55",
                "-P",
                "-F",
                "#{pane_id}",
                "-t",
                "%10",
                "render",
            ],
            "%20\n",
        ),
        (["display-message", "-p", "-t", "%10", "#{pane_width}"], "100\n"),
        (["display-message", "-p", "-t", "%20", "#{pane_height}"], "30\n"),
        (["attach", "-t", "session"], ""),
        (["bind-key", "-T", "root", "q", "if-shell", "-F", "1", "quit"], ""),
    ],
)
def test_executable_tmux_supported_commands(tmp_path, monkeypatch, args, stdout):
    monkeypatch.setenv("FAKE_TMUX_LOG", str(tmp_path / "tmux.jsonl"))
    monkeypatch.setenv("FAKE_TMUX_BIND_ARG_THRESHOLD", "800")
    fixture = Path(__file__).with_name("fixtures") / "fake_tmux.py"
    result = subprocess.run(
        [sys.executable, str(fixture), "-L", "socket", *args],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    assert result.stdout == stdout
    assert read_fake_tmux_commands(tmp_path / "tmux.jsonl") == [args]


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ([], "Unsupported tmux"),
        (["unknown-command"], "Unsupported tmux"),
        (["-L"], "Unsupported tmux socket"),
        (["display-message", "#{pane_width}"], "Unsupported tmux"),
        (["display-message", "-p", "-t", "%10", "#{unknown}"], "Unsupported tmux"),
        (["has-session", "-t"], "Unsupported tmux"),
        (
            ["bind-key", "-T", "root", "q", "if-shell", "-F", "1", "x" * 801],
            "command too long",
        ),
    ],
)
def test_executable_tmux_rejects_unsupported_commands(
    tmp_path, monkeypatch, args, message
):
    monkeypatch.setenv("FAKE_TMUX_LOG", str(tmp_path / "tmux.jsonl"))
    monkeypatch.setenv("FAKE_TMUX_BIND_ARG_THRESHOLD", "800")
    fixture = Path(__file__).with_name("fixtures") / "fake_tmux.py"
    result = subprocess.run(
        [sys.executable, str(fixture), *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 1
    assert message in result.stderr
    assert "Traceback" not in result.stderr

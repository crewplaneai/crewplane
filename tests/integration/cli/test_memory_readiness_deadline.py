"""Passive readiness shares the numerical compilation's existing deadline."""

import asyncio
import os
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from rich.console import Console
from typer.testing import CliRunner

from crewplane.architecture import safe_file_reads
from crewplane.artifacts.memory import (
    asset_acquisition,
    asset_installation,
    runtime_integrity,
    scoring_assets,
    snapshot,
)
from crewplane.artifacts.memory.asset_installation import (
    inspect_installation,
    installation_transaction,
    publish_installation,
)
from crewplane.cli.app import app
from crewplane.cli.memory import preflight
from crewplane.cli.run.preflight import compile_workflow_preview
from crewplane.core.memory import policy
from crewplane.core.preflight.models import PreflightExecutionPlan
from crewplane.core.preflight.source import PreflightWorkflowSource
from tests.helpers.hybrid_memory import IDENTITY, enable_numerical_evaluation
from tests.helpers.memory import compatible_lesson, initialize_memory
from tests.helpers.memory_asset_profile import (
    install_fixture_runtime,
    write_release_bundle,
)
from tests.helpers.platforms import requires_project_memory
from tests.helpers.project_memory import memory_config, memory_workflow
from tests.integration.cli.repeat_force_run_support import (
    create_project,
    filesystem_snapshot,
)
from tests.integration.cli.workflow_runner_support import run_directories

pytestmark = requires_project_memory


@pytest.mark.parametrize("command", ["validate", "dry-run", "run"])
def test_empty_literal_collection_ignores_expired_recall_deadline(
    tmp_path, monkeypatch, command
):
    from crewplane.cli.memory import recall

    monkeypatch.chdir(tmp_path)
    project = create_project(tmp_path, None, 1)
    project.config["settings"]["max_concurrent_nodes"] = 2
    project.workflow["nodes"] = [
        dict(
            id="files", mode="foreach", workflow="child.md", item_input="item", items=[]
        )
    ]
    project.prompts = {"files": "<!-- Empty collection -->"}
    project.workflow_path.with_name("child.md").write_bytes(b"""---
name: Inspect file
inputs: {item: item}
nodes:
  - {id: item, mode: input, source: "{{file:absent.json}}"}
  - {id: inspect, mode: parallel, needs: [item], providers: [alpha]}
---
## inspect
Inspect {{item.output}}
""")
    project.write()
    initialize_memory(
        tmp_path, compatible_lesson(title="Inspect", body="Read carefully.")
    )
    capture = preflight.capture_preflight
    clock = SimpleNamespace(monotonic=Mock(return_value=0.0))
    for module in (preflight, policy, safe_file_reads):
        monkeypatch.setattr(module, "time", clock)

    def expire_after_capture(*args, **kwargs):
        captured = capture(*args, **kwargs)
        assert not isinstance(captured, preflight.PreflightCompilationPreview)
        assert captured.options.memory_deadline is not None
        assert not captured.memory_roles
        clock.monotonic.return_value = captured.options.memory_deadline + 1
        return captured

    resolve = AsyncMock()
    monkeypatch.setattr(preflight, "capture_preflight", expire_after_capture)
    monkeypatch.setattr(recall, "resolve_recall", resolve)
    before = filesystem_snapshot(tmp_path)
    if command == "validate":
        result = CliRunner().invoke(
            app,
            [
                "validate",
                str(project.workflow_path),
                "--config",
                str(project.config_path),
            ],
        )
    elif command == "dry-run":
        result = project.run("--no-live", "--dry-run")
    else:
        result = project.run("--no-live")
    assert result.exit_code == 0, (result.output, result.exception)
    resolve.assert_not_called()
    assert "recall pending" not in result.output
    assert "Project memory recall failed" not in result.output
    if command == "run":
        (run,) = run_directories(tmp_path)
        plan = PreflightExecutionPlan.model_validate_json(
            (run / "preflight/execution-plan.json").read_bytes()
        )
        assert plan.memory_recall_completed and not plan.memory_selections
    else:
        assert filesystem_snapshot(tmp_path) == before


@pytest.mark.parametrize("phase", ["selection_validation", "plan_sizing"])
@pytest.mark.parametrize("command", ["validate", "dry-run"])
def test_read_only_finalization_timeout_leaves_recall_pending(
    tmp_path, monkeypatch, phase, command
):
    from crewplane.core.preflight.staging import CapturedCompilation
    from tests.helpers.memory_runtime import select_candidates

    monkeypatch.chdir(tmp_path)
    project = create_project(tmp_path, None, 1)
    initialize_memory(
        tmp_path, compatible_lesson(title="Request", body="Read carefully.")
    )
    select_candidates(monkeypatch)
    initial = project.run("--no-live")
    assert initial.exit_code == 0, initial.output
    before = filesystem_snapshot(tmp_path)
    owner, method = (
        (CapturedCompilation, "validate_selections")
        if phase == "selection_validation"
        else (preflight, "memory_execution_plan_size")
    )
    original = getattr(owner, method)
    expired = []

    def expire(target, *args, **kwargs):
        if isinstance(target, CapturedCompilation):
            selected = args[0]
        else:
            selected = target.memory_selections
        if any(item.rendered for item in selected):
            expired.append(phase)
            raise TimeoutError
        return original(target, *args, **kwargs)

    monkeypatch.setattr(owner, method, expire)
    if command == "validate":
        result = CliRunner().invoke(
            app,
            [
                "validate",
                str(project.workflow_path),
                "--config",
                str(project.config_path),
            ],
        )
    else:
        result = project.run("--no-live", "--dry-run")
    assert result.exit_code == 0, result.output
    assert expired == [phase]
    assert "recall pending for 1 task roles" in result.output
    assert "would_" not in result.output
    if command == "dry-run":
        assert "Resume advisory unavailable until recall completes" in result.output
    assert filesystem_snapshot(tmp_path) == before


@pytest.mark.parametrize("writable", [True, False])
def test_workspace_blocks_execution_but_preview_counts_only_pending_targets(
    monkeypatch, writable
):
    from crewplane.cli.memory import recall

    config = memory_config()
    config.settings.workspace.enabled = True
    captured = SimpleNamespace(
        config=config,
        options=SimpleNamespace(memory_deadline=10.0, memory_cache_writable=writable),
        memory_roles=("eligible", "ineligible"),
    )
    monkeypatch.setattr(policy, "time", SimpleNamespace(monotonic=lambda: 0.0))
    request = SimpleNamespace(membership={"t0": ("m0",)})
    monkeypatch.setattr(recall, "prepare_request", Mock(return_value=request))
    preview = Mock()
    monkeypatch.setattr(recall, "structural_preview", preview)
    blocked = Mock(return_value="Missing trusted workspace snapshot.")
    monkeypatch.setattr(recall, "workspace_real_execution_error", blocked)
    prepare = Mock(side_effect=ValueError("Selector unavailable"))
    monkeypatch.setattr(recall.Selector, "prepare", prepare)

    result = asyncio.run(recall.resolve_recall(captured))

    if writable:
        assert result is None
        blocked.assert_called_once_with(config, preview.return_value)
        prepare.assert_not_called()
    else:
        assert result is preview.return_value
        blocked.assert_not_called()
        preview.assert_called_once_with(captured, 1)


@pytest.mark.parametrize(
    "outcome", ["timeout", "failure", "selection_validation", "plan_sizing"]
)
def test_selector_failure_finalizes_original_capture_once(
    tmp_path, monkeypatch, outcome
):
    from crewplane.cli.memory.recall import Selector
    from crewplane.core.preflight.staging import CapturedCompilation
    from tests.helpers.memory_runtime import recall_document

    monkeypatch.chdir(tmp_path)
    project = create_project(tmp_path, None, 1)
    project.prompts = {"node0": "Inspect {{file:request.md}}"}
    project.write()
    request = tmp_path / "request.md"
    request.write_bytes(b"Original request.")
    initialize_memory(
        tmp_path, compatible_lesson(title="Request", body="Read carefully.")
    )
    now = [0.0]
    clock = SimpleNamespace(monotonic=lambda: now[0])
    monkeypatch.setattr(preflight, "time", clock)
    monkeypatch.setattr(policy, "time", clock)
    monkeypatch.setattr(safe_file_reads, "time", clock)
    capture = Mock(wraps=preflight.capture_preflight)
    finalize = Mock(wraps=preflight.finalize_preflight)
    monkeypatch.setattr(preflight, "capture_preflight", capture)
    monkeypatch.setattr(preflight, "finalize_preflight", finalize)

    if outcome in {"selection_validation", "plan_sizing"}:
        owner, method = (
            (CapturedCompilation, "validate_selections")
            if outcome == "selection_validation"
            else (preflight, "memory_execution_plan_size")
        )
        original = getattr(owner, method)

        def expire(*args, **kwargs):
            now[0] = preflight.SCORING_TIMEOUT_SECONDS + 1
            return original(*args, **kwargs)

        monkeypatch.setattr(owner, method, expire)

    calls = []

    async def interrupt(selector):
        calls.append(selector)
        request.write_bytes(b"Edited after capture.")
        if outcome in {"selection_validation", "plan_sizing"}:
            section = selector.request.membership["t0"][0]
            return selector.request.resolve(
                recall_document([dict(target_id="t0", section_ids=[section])])
            )
        if outcome == "timeout":
            now[0] = preflight.SCORING_TIMEOUT_SECONDS + 1
            return preflight.empty_selections(selector.request.roles)
        raise ValueError("Invalid recall")

    monkeypatch.setattr(Selector, "execute", interrupt)
    result = project.run("--no-live")
    assert result.exit_code == 0, result.output
    assert "Project memory recall failed" in result.output
    assert len(calls) == 1
    assert sum(call.args[0].uses_memory for call in capture.call_args_list) == 1
    assert sum(call.args[0].source.uses_memory for call in finalize.call_args_list) == 1
    (run,) = [p for p in run_directories(tmp_path) if p.name.startswith("repeat--")]
    plan = PreflightExecutionPlan.model_validate_json(
        (run / "preflight/execution-plan.json").read_bytes()
    )
    assert not plan.memory_recall_completed
    assert "Original request." in plan.memory_selections[0].query.text
    assert not plan.memory_selections[0].rendered


def test_workflow_runs_when_markdown_capture_exhausts_the_deadline(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    project = create_project(tmp_path, None, 1)
    project.workflow["memory"] = True
    project.write()
    initialize_memory(
        tmp_path, compatible_lesson(title="Protected reads", body="Retain protections.")
    )
    now = [0.0]
    clock = SimpleNamespace(monotonic=lambda: now[0])
    monkeypatch.setattr(preflight, "time", clock)
    monkeypatch.setattr(policy, "time", clock)
    monkeypatch.setattr(safe_file_reads, "time", clock)
    read = snapshot.read_contained_bytes

    def exhaust_deadline(*args):
        data = read(*args)
        now[0] = preflight.SCORING_TIMEOUT_SECONDS + 1
        return data

    monkeypatch.setattr(snapshot, "read_contained_bytes", exhaust_deadline)
    result = CliRunner().invoke(
        app,
        [
            "run",
            "--tasks",
            str(project.workflow_path),
            "--config",
            str(project.config_path),
            "--no-live",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Project memory unavailable" in result.output
    (run,) = [p for p in run_directories(tmp_path) if p.name.startswith("repeat--")]
    plan = PreflightExecutionPlan.model_validate_json(
        (run / "preflight/execution-plan.json").read_bytes()
    )
    assert plan.memory_selections
    for selection in plan.memory_selections:
        assert selection.memory_status == "unavailable"
        assert "Whole memory compilation deadline" in selection.diagnostic
        assert not selection.selected
        assert not selection.rendered


@pytest.mark.parametrize("command", ["run", "search"])
def test_semantic_timeout_preserves_lexical_search_and_a_runnable_plan(
    tmp_path, monkeypatch, command
):
    monkeypatch.chdir(tmp_path)
    project = create_project(tmp_path, None, 1)
    project.workflow["memory"] = True
    project.prompts["node0"] = "Review protected reads."
    project.write()
    initialize_memory(
        tmp_path, compatible_lesson(title="Protected reads", body="Retain protections.")
    )
    now = [0.0]
    clock = SimpleNamespace(monotonic=lambda: now[0])
    monkeypatch.setattr(preflight, "time", clock)
    monkeypatch.setattr(policy, "time", clock)
    monkeypatch.setattr(safe_file_reads, "time", clock)

    def prepared(root, deadline):
        assert root == tmp_path
        assert deadline > now[0]
        return nullcontext(SimpleNamespace(identity=IDENTITY))

    enable_numerical_evaluation(monkeypatch)
    monkeypatch.setattr(preflight, "use_prepared_assets", prepared)

    async def exhaust_scoring_budget(request, assets, remaining):
        assert request.identity == assets.identity == IDENTITY
        now[0] += remaining
        raise TimeoutError("Semantic scorer timed out.")

    dense = AsyncMock(side_effect=exhaust_scoring_budget)
    monkeypatch.setattr(preflight, "score_dense", dense)
    arguments = ["memory", "search", "protected reads"]
    if command == "run":
        arguments = [
            "run",
            "--tasks",
            str(project.workflow_path),
            "--config",
            str(project.config_path),
            "--no-live",
        ]

    result = CliRunner().invoke(app, arguments)

    assert result.exit_code == 0, result.output
    if command == "run":
        dense.assert_not_awaited()
        (run,) = [
            path
            for path in run_directories(tmp_path)
            if path.name.startswith("repeat--")
        ]
        plan = PreflightExecutionPlan.model_validate_json(
            (run / "preflight/execution-plan.json").read_bytes()
        )
        assert plan.workflow_signature and plan.memory_recall_completed
        assert all(
            selection.retrieval_mode == "model" for selection in plan.memory_selections
        )
    else:
        dense.assert_awaited_once()
        assert "Retain protections." in result.output


@pytest.mark.parametrize(
    "phase",
    [
        "prepare_project",
        "capture_preflight",
    ],
)
def test_expired_recall_budget_preserves_the_workflow_plan(
    tmp_path, monkeypatch, phase
):
    initialize_memory(
        tmp_path, compatible_lesson(title="Protected reads", body="Retain protections.")
    )
    now = [0.0]
    clock = SimpleNamespace(monotonic=lambda: now[0])
    monkeypatch.setattr(preflight, "time", clock)
    monkeypatch.setattr(policy, "time", clock)
    monkeypatch.setattr(safe_file_reads, "time", clock)
    monkeypatch.setattr(preflight, "SCORING_TIMEOUT_SECONDS", 1.0)
    dense = AsyncMock()
    monkeypatch.setattr(preflight, "score_dense", dense)
    work = getattr(preflight, phase)

    def consume_remaining_budget(*args, **kwargs):
        if phase == "capture_preflight":
            now[0] = 1.1
        result = work(*args, **kwargs)
        now[0] = 1.1
        return result

    monkeypatch.setattr(preflight, phase, consume_remaining_budget)
    source = PreflightWorkflowSource.from_workflow(
        memory_workflow("Use protected reads"), project_memory_enabled=True
    )
    preview = compile_workflow_preview(
        memory_config(), source, Console(), True, "read_only", tmp_path
    )
    assert not preview.has_errors(), preview.diagnostics
    assert preview.workflow_signature
    assert preview.memory_selections
    for selection in preview.memory_selections:
        assert selection.memory_status == "unavailable"
        assert not selection.selected and not selection.rendered
        assert "Whole memory compilation deadline" in selection.diagnostic
    assert any(
        "Whole memory compilation deadline" in item.message
        for item in preview.diagnostics
    )
    dense.assert_not_awaited()


@pytest.mark.parametrize("component", ["interpreter", "wheel", "package", "model"])
def test_readiness_deadline_stops_verification_before_numerical_launch(
    tmp_path: Path, monkeypatch, component
):
    source, cache, project = (
        tmp_path / name for name in ("source", "cache", "project")
    )
    project.mkdir()
    profile = write_release_bundle(source, matching_interpreter=True)
    runtime = profile.runtime_for_current_platform()

    async def install():
        async with installation_transaction(profile, cache) as generation:
            asset_acquisition.acquire_bundle(profile, runtime, generation, source)
            install_fixture_runtime(generation, runtime)
            publish_installation(profile, cache, generation, runtime)

    asyncio.run(install())
    generation = inspect_installation(profile, cache).generation
    site = f"runtime/lib/python{runtime.python_version}/site-packages"
    target = (
        generation
        / {
            "interpreter": "runtime/bin/python",
            "wheel": runtime.packages[0].path,
            "package": f"{site}/numpy/__init__.py",
            "model": "encoder/model.onnx_data",
        }[component]
    )
    target_inode = target.stat().st_ino
    installed_inodes = {
        path.stat().st_ino for path in generation.rglob("*") if path.is_file()
    }
    before = filesystem_snapshot(tmp_path)
    now = [10.0]
    deadline = 10.5
    expired_reads = []
    original_read = os.read

    def read(descriptor, count):
        inode = os.fstat(descriptor).st_ino
        if inode in installed_inodes and now[0] >= deadline:
            expired_reads.append(inode)
        payload = original_read(descriptor, count)
        if inode == target_inode and payload:
            now[0] += 1.0
        return payload

    clock = SimpleNamespace(monotonic=lambda: now[0])
    for module in (
        preflight,
        safe_file_reads,
        policy,
        asset_acquisition,
        runtime_integrity,
        scoring_assets,
    ):
        monkeypatch.setattr(module, "time", clock, raising=False)
    monkeypatch.setattr(safe_file_reads.os, "read", read)
    monkeypatch.setattr(asset_installation, "resolve_release_profile", lambda: profile)
    dense, rerank = AsyncMock(), AsyncMock()
    monkeypatch.setattr(preflight, "score_dense", dense)
    monkeypatch.setattr(preflight, "score_rerank", rerank)
    from tests.helpers.project_memory import markdown_role

    role = markdown_role(
        "protected reads",
        compatible_lesson(title="protected reads", body="Retain protections."),
    )
    monkeypatch.setattr(preflight, "SCORING_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(
        asset_installation, "resolve_cache_root", Mock(return_value=cache)
    )
    (result,) = asyncio.run(
        preflight.score_roles((role,), project, False, evaluate_numerical=True)
    )
    assert result.retrieval_mode == "lexical"
    assert now[0] == 11.0
    assert expired_reads == []
    dense.assert_not_awaited()
    rerank.assert_not_awaited()
    assert filesystem_snapshot(tmp_path) == before

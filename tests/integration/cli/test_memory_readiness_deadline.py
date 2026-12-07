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
from crewplane.core.memory.candidates import LessonProposal
from crewplane.core.preflight.models import PreflightExecutionPlan
from crewplane.core.preflight.source import PreflightWorkflowSource
from tests.helpers.hybrid_memory import IDENTITY, enable_numerical_evaluation
from tests.helpers.memory import initialize_memory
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


def test_workflow_runs_when_markdown_capture_exhausts_the_deadline(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    project = create_project(tmp_path, None, 1)
    project.workflow["memory"] = True
    project.config["settings"]["memory"] = {"learn": False}
    project.write()
    initialize_memory(
        tmp_path, LessonProposal(title="Protected reads", body="Retain protections.")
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
    (run,) = run_directories(tmp_path)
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
    project.config["settings"]["memory"] = {"learn": False}
    project.prompts["node0"] = "Review protected reads."
    project.write()
    initialize_memory(
        tmp_path, LessonProposal(title="Protected reads", body="Retain protections.")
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
    dense.assert_awaited_once()
    if command == "run":
        (run,) = run_directories(tmp_path)
        plan = PreflightExecutionPlan.model_validate_json(
            (run / "preflight/execution-plan.json").read_bytes()
        )
        assert plan.workflow_signature
        assert any(
            selection.retrieval_mode == "lexical"
            and "Semantic scorer unavailable" in selection.diagnostic
            and "Retain protections." in selection.rendered
            for selection in plan.memory_selections
        )
    else:
        assert "Retain protections." in result.output


@pytest.mark.parametrize(
    "phase",
    [
        "prepare_project",
        "capture_preflight",
        "keyword_rankings",
        "finalize_preflight",
        "memory_execution_plan_size",
    ],
)
def test_expired_recall_budget_preserves_the_workflow_plan(
    tmp_path, monkeypatch, phase
):
    initialize_memory(
        tmp_path, LessonProposal(title="Protected reads", body="Retain protections.")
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
        LessonProposal(title="protected reads", body="Retain protections."),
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

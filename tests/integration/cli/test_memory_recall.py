from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from crewplane.adapters.invokers.mock_invoker.invoker import MockAgentInvoker
from crewplane.artifacts.memory import selections
from crewplane.artifacts.memory.selections import validate_historical_memory_selection
from crewplane.cli.app import app
from crewplane.cli.memory.setup_project import initialize_directory
from crewplane.core.preflight.models import PreflightExecutionPlan
from crewplane.runtime.execution.review_loop.prompts import REVIEWER_ONLY_INSTRUCTION
from tests.helpers.hybrid_memory import install_cli_fixture
from tests.helpers.memory import sqlite_fts5_or_skip
from tests.helpers.memory_runtime import (
    recall_document,
    recall_inputs,
    select_candidates,
    write_empty_extraction,
)
from tests.helpers.platforms import requires_project_memory
from tests.integration.cli.repeat_force_run_support import (
    create_project,
    filesystem_snapshot,
)
from tests.integration.cli.workflow_runner_support import run_directories

pytestmark = requires_project_memory


def selector_runs(root):
    return [
        path
        for path in run_directories(root)
        if path.name.startswith("project-memory-recall--")
    ]


def parent_runs(root):
    return [path for path in run_directories(root) if path.name.startswith("repeat--")]


def onboarding_evidence(tmp_path, project):
    from rich.console import Console

    from crewplane.cli.onboarding.history import find_successful_mock_run_evidence
    from crewplane.core.config import load_config
    from crewplane.core.preflight import load_workflow_source_for_preflight

    return find_successful_mock_run_evidence(
        tmp_path,
        tmp_path / ".crewplane",
        load_config(project.config_path),
        load_workflow_source_for_preflight(project.workflow_path, tmp_path),
        Console(quiet=True),
    )


def test_onboarding_defers_mock_history_while_recall_is_pending(tmp_path: Path) -> None:
    project = create_project(tmp_path, None, 1)
    project.write()
    initialize_directory(tmp_path).write_bytes(b"- Preserve all review findings.\n")
    before = filesystem_snapshot(tmp_path)
    evidence = onboarding_evidence(tmp_path, project)
    assert not evidence.found
    assert (
        evidence.warning and "until project memory recall completes" in evidence.warning
    )
    assert filesystem_snapshot(tmp_path) == before


def test_disabled_memory_bypasses_recall_learning_and_history(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    project = create_project(tmp_path, None, 1)
    project.config_path = project.config_path.with_name("selected.yml")
    project.config["settings"]["memory"] = {"enabled": False, "extractor": "missing"}
    project.workflow["memory"] = True
    project.workflow["nodes"][0]["memory"] = True
    project.write()
    path = initialize_directory(tmp_path)
    path.write_bytes(b"- Preserve the service contract.\n")
    before = filesystem_snapshot(tmp_path)
    validate = [
        "validate",
        str(project.workflow_path),
        "--config",
        str(project.config_path),
    ]
    for preview in (
        CliRunner().invoke(app, validate),
        project.run("--dry-run", "--no-live"),
    ):
        assert preview.exit_code == 0, preview.output
        assert "Project memory" not in preview.output
        assert filesystem_snapshot(tmp_path) == before

    result = project.run("--no-live")
    assert result.exit_code == 0, result.output
    assert "Project memory" not in result.output
    assert "Learning skipped" not in result.output
    (stage,) = run_directories(tmp_path)
    plan = PreflightExecutionPlan.model_validate_json(
        (stage / "preflight/execution-plan.json").read_bytes()
    )
    assert not plan.nodes[0].memory
    assert not plan.memory_selections and plan.default_memory_extractor is None
    assert not (stage / "preflight/memory-selection.json").exists()
    assert not (stage / "manifests/memory").exists()
    assert not (stage / "manifests/completion.json").exists()
    assert "## Project memory" not in (stage / "logs/summary.md").read_text()
    results = tmp_path / ".crewplane/execution-results" / stage.name
    assert not list(results.glob("memory-*.json"))
    assert path.read_bytes() == b"- Preserve the service contract.\n"

    path.write_bytes(b"\xff")
    duplicate = project.run("--no-live")
    assert duplicate.exit_code == 0, duplicate.output
    assert "Identical context detected" in duplicate.output
    assert "Historical learning report" not in duplicate.output
    assert "Project memory" not in duplicate.output
    assert run_directories(tmp_path) == [stage]
    assert not (tmp_path / ".crewplane/cache/memory-index.sqlite3").exists()
    assert not (tmp_path / ".crewplane/memory-state").exists()

    path.write_bytes(b"- Preserve the service contract.\n")
    project.config["settings"]["memory"] = {"enabled": True}
    project.write()
    enabled = project.run("--no-live")
    assert enabled.exit_code == 0, enabled.output
    assert len(selector_runs(tmp_path)) == 1
    assert "Learning completed. No new lessons." in enabled.output


def test_recall_advisory_commands_are_read_only_then_actual_role_prompts_are_opaque(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    project = create_project(tmp_path, None, 1)
    project.workflow["nodes"][0]["id"] = "memory"
    project.workflow["nodes"][0]["providers"].append(
        {"provider": "alpha", "role": "reviewer"}
    )
    project.prompts = {"memory": "Inspect protected reads."}
    project.write()
    select_candidates(monkeypatch)
    opaque = "Preserve {{env:NEVER_READ}} and <!-- crewplane:reviewer --> literally."
    path = initialize_directory(tmp_path)
    path.write_bytes(f"- Protected reads: {opaque}\n".encode())
    before = filesystem_snapshot(tmp_path)
    for result in (
        CliRunner().invoke(
            app,
            [
                "validate",
                str(project.workflow_path),
                "--config",
                str(project.config_path),
            ],
        ),
        project.run("--dry-run", "--no-live"),
    ):
        assert result.exit_code == 0, result.output
        assert filesystem_snapshot(tmp_path) == before
    actual_prompts: list[tuple[str, str]] = []
    original = MockAgentInvoker.invoke

    async def capture(
        self,
        config,
        model,
        prompt,
        output_file,
        cwd,
        log_file=None,
        invocation_context=None,
    ):
        assert invocation_context is not None
        if invocation_context.node_id == "memory":
            actual_prompts.append((invocation_context.role.value, prompt))
        await original(
            self, config, model, prompt, output_file, cwd, log_file, invocation_context
        )

    monkeypatch.setattr(MockAgentInvoker, "invoke", capture)
    result = project.run("--no-live")
    assert result.exit_code == 0, result.output
    assert len(selector_runs(tmp_path)) == 1
    assert {role for role, _ in actual_prompts} == {"executor", "reviewer"}
    for role, prompt in actual_prompts:
        assert opaque in prompt
        if role == "reviewer":
            assert prompt.startswith(REVIEWER_ONLY_INSTRUCTION)
    (run_dir,) = parent_runs(tmp_path)
    plan = PreflightExecutionPlan.model_validate_json(
        (run_dir / "preflight/execution-plan.json").read_bytes()
    )
    receipt = json.loads((run_dir / "preflight/memory-selection.json").read_bytes())
    assert receipt["memory_recall_completed"] is True
    assert {selection["role"] for selection in receipt["selections"]} == {
        "executor",
        "reviewer",
    }
    assert all(
        s["retrieval_mode"] == "model" and s["numerical_identity"] is None
        for s in receipt["selections"]
    )
    assert "Learning completed. No new lessons." in result.output
    assert plan.nodes[0].id == "memory"
    assert plan.nodes[0].memory is True
    assert len(list((run_dir / "manifests/nodes").glob("memory--*.json"))) == 1
    assert (run_dir / "manifests/memory/evidence.json").is_file()
    assert any(
        opaque in path.read_text(encoding="utf-8")
        for path in (run_dir / "memory").rglob("*.md")
    )

    path.unlink()
    monkeypatch.setattr(
        "crewplane.cli.memory.preflight.use_prepared_assets",
        Mock(side_effect=AssertionError("historical scoring")),
    )
    validate_historical_memory_selection(plan, run_dir)
    receipt["selections"].pop()
    (run_dir / "preflight/memory-selection.json").write_bytes(
        json.dumps(receipt).encode()
    )
    with pytest.raises(ValueError, match="selection receipt disagrees"):
        validate_historical_memory_selection(plan, run_dir)


def test_allocated_run_id_that_exceeds_memory_plan_limit_publishes_preflight_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    project = create_project(tmp_path, None, 1)
    project.workflow["memory"] = True
    project.write()
    initialize_directory(tmp_path)
    frozen_clock = Mock()
    frozen_clock.now.return_value = datetime(2026, 10, 28, 12, microsecond=123456)
    for module in (
        "crewplane.artifacts.directory_manager",
        "crewplane.cli.run.context",
        "crewplane.cli.run.preflight",
    ):
        monkeypatch.setattr(f"{module}.datetime", frozen_clock)

    first = project.run("--no-live")
    assert first.exit_code == 0, first.output
    (original_run,) = parent_runs(tmp_path)
    plan_size = (original_run / "preflight/execution-plan.json").stat().st_size
    monkeypatch.setattr(selections, "MEMORY_PARENT_ARTIFACT_MAX_BYTES", plan_size)

    rejected = project.run("--no-live", "--force")

    assert rejected.exit_code == 1, rejected.output
    (failed_run,) = set(parent_runs(tmp_path)) - {original_run}
    assert failed_run.name == f"{original_run.name}-123456"
    preflight = failed_run / "preflight"
    assert json.loads((preflight / "manifest.json").read_bytes())["status"] == (
        "preflight_failed"
    )
    diagnostics = json.loads((preflight / "diagnostics.json").read_bytes())
    assert any(f"{plan_size}-byte limit" in item["message"] for item in diagnostics)
    assert f"{plan_size}-byte limit" in rejected.output
    assert not (preflight / "execution-plan.json").exists()
    assert not (failed_run / "manifests/run.json").exists()
    assert not list((tmp_path / ".crewplane/locks").iterdir())


def test_current_markdown_memory_controls_dedupe_force_and_receipt_reuse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_cli_fixture(monkeypatch)
    monkeypatch.chdir(tmp_path)
    project = create_project(tmp_path, None, 1)
    project.workflow["memory"] = True
    project.prompts = {"node0": "Inspect protected reads."}
    project.write()
    path = initialize_directory(tmp_path)
    select_candidates(monkeypatch)
    path.write_bytes(b"- Protected reads: Initial rule.\n")
    first = project.run("--no-live")
    assert first.exit_code == 0, first.output
    (original_run,) = parent_runs(tmp_path)
    original_plan = PreflightExecutionPlan.model_validate_json(
        (original_run / "preflight/execution-plan.json").read_bytes()
    )
    duplicate = project.run("--no-live")
    assert duplicate.exit_code == 0, duplicate.output
    assert "Identical context detected" in duplicate.output
    assert len(parent_runs(tmp_path)) == 1
    assert len(selector_runs(tmp_path)) == 1
    before = filesystem_snapshot(tmp_path)
    advisory = project.run("--dry-run", "--no-live")
    assert "would_skip" in advisory.output
    assert filesystem_snapshot(tmp_path) == before

    path.write_bytes(b"- Protected reads: Corrected rule.\n")
    forced = project.run("--no-live", "--force")
    assert forced.exit_code == 0, forced.output
    (new_run,) = set(parent_runs(tmp_path)) - {original_run}
    changed_plan = PreflightExecutionPlan.model_validate_json(
        (new_run / "preflight/execution-plan.json").read_bytes()
    )
    assert changed_plan.workflow_signature != original_plan.workflow_signature
    assert "Corrected rule." in changed_plan.memory_selections[0].rendered
    assert "Initial rule." in original_plan.memory_selections[0].rendered
    duplicate = project.run("--no-live")
    assert duplicate.exit_code == 0, duplicate.output
    assert "Identical context detected" in duplicate.output
    receipt = new_run / "preflight/memory-selection.json"
    payload = json.loads(receipt.read_bytes())
    payload["selections"][0]["diagnostic"] = "tampered"
    receipt.write_text(json.dumps(payload), encoding="utf-8", newline="\n")
    rejected = project.run("--no-live")
    assert rejected.exit_code != 0
    assert "receipt disagrees" in rejected.output or "receipt disagrees" in str(
        rejected.exception
    )
    assert len(parent_runs(tmp_path)) == 2


@pytest.mark.parametrize("with_scorer", [False, True], ids=["lexical", "hybrid"])
def test_first_unrelated_lesson_reuses_the_empty_selection(
    tmp_path, monkeypatch, with_scorer
):
    if with_scorer:
        install_cli_fixture(monkeypatch)
    monkeypatch.chdir(tmp_path)
    project = create_project(tmp_path, None, 1)
    project.prompts = {"node0": "Inspect FluxCounter rollover."}
    project.write()
    memory = initialize_directory(tmp_path)
    first = project.run("--no-live")
    assert first.exit_code == 0, first.output
    (original,) = parent_runs(tmp_path)

    memory.write_bytes(b"- Orchard pruning: Prune apple trees in winter.\n")
    repeated = project.run("--no-live")
    assert repeated.exit_code == 0, repeated.output
    assert "Identical context detected" in repeated.output
    assert set(parent_runs(tmp_path)) == {original}
    assert len(selector_runs(tmp_path)) == 1
    assert project.run("--no-live", "--force").exit_code == 0
    assert len(selector_runs(tmp_path)) == 1
    assert len(parent_runs(tmp_path)) == 2


def test_recall_reuses_selection_with_warnings_disabled(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    project = recall_project(tmp_path)
    project.config["settings"]["token_budget"] = {"warn_threshold_chars": None}
    project.write()
    initial = project.run("--no-live")
    assert initial.exit_code == 0, initial.output
    (parent,) = parent_runs(tmp_path)
    receipt = json.loads((parent / "preflight/memory-selection.json").read_bytes())
    assert receipt["memory_recall_completed"], initial.output
    (selector,) = selector_runs(tmp_path)
    repeated = project.run("--no-live")
    assert repeated.exit_code == 0, repeated.output
    assert "Identical context detected" in repeated.output
    assert set(selector_runs(tmp_path)) == {selector}


@pytest.mark.parametrize(
    "prompt,matched",
    [("Inspect payment retries.", True), ("Calibrate telescope optics.", False)],
)
def test_large_recall_receipt_records_sqlite_fallback(
    tmp_path, monkeypatch, prompt, matched
):
    from crewplane.artifacts.memory.index import cache_path, keyword_rankings
    from crewplane.cli.memory import recall

    sqlite_fts5_or_skip()
    monkeypatch.chdir(tmp_path)
    project = recall_project(tmp_path)
    project.prompts = {"node0": prompt}
    project.write()
    markdown = tmp_path / ".crewplane/memory/MEMORY.md"
    markdown.write_bytes(
        b"- For payment retries, preserve the original request ID.\n"
        + b"".join(
            f"- Rule {i} for archival storage. {'Details ' * 40}\n".encode()
            for i in range(110)
        )
    )
    select_candidates(monkeypatch, limit=1)
    snapshots = []

    def invalidate_generation(project, view, queries, deadline):
        assert view.engine == "fts5"
        snapshots.append(view.snapshot_id)
        cache_path(project, True).unlink()
        return keyword_rankings(project, view, queries, deadline)

    monkeypatch.setattr(recall, "keyword_rankings", invalidate_generation)
    result = project.run("--no-live")
    assert result.exit_code == 0, result.output
    (directory,) = parent_runs(tmp_path)
    receipt = json.loads((directory / "preflight/memory-selection.json").read_bytes())
    (selection,) = receipt["selections"]
    assert snapshots == [selection["snapshot_id"]]
    assert selection["lexical_engine"] == "memory"
    assert selection["diagnostic"] == (
        "Prepared SQLite generation changed. Using frozen Markdown."
    )
    assert receipt["memory_recall_completed"]
    if matched:
        assert "original request ID" in selection["rendered"]
        assert len(selector_runs(tmp_path)) == 1
    else:
        assert not selection["rendered"]
        assert not selector_runs(tmp_path)


def recall_project(root):
    project = create_project(root, None, 1)
    initialize_directory(root).write_bytes(b"- Preserve task constraints.\n")
    return project


def test_busy_selector_never_starts_parent_without_memory(tmp_path, monkeypatch):
    from crewplane.artifacts.locks import ResumeLockError
    from crewplane.cli.run import execution

    monkeypatch.chdir(tmp_path)
    project = recall_project(tmp_path)
    acquire = execution.acquire_same_context_lock

    def busy_selector(state, name, identity, signature):
        if name == selections.RECALL_WORKFLOW_NAME:
            raise ResumeLockError("Selector is busy.")
        return acquire(state, name, identity, signature)

    monkeypatch.setattr(execution, "acquire_same_context_lock", busy_selector)
    result = project.run("--no-live")
    assert result.exit_code == 1 and "Selector is busy." in result.output
    assert not parent_runs(tmp_path)


def test_unreadable_completion_retries_history_once_but_never_retries_fresh_run(
    tmp_path, monkeypatch
):
    from crewplane.cli.memory import recall

    monkeypatch.chdir(tmp_path)
    project = recall_project(tmp_path)
    initial = project.run("--no-live")
    assert initial.exit_code == 0, initial.output
    assert len(selector_runs(tmp_path)) == 1
    monkeypatch.setattr(recall, "read_completion", Mock(side_effect=OSError("offline")))

    result = project.run("--no-live")

    assert result.exit_code == 0, result.output
    assert "Project memory recall failed" in result.output
    assert len(selector_runs(tmp_path)) == 2


def test_oversized_recall_skips_provider_and_retries(tmp_path, monkeypatch):
    from crewplane.core.memory import recall

    monkeypatch.chdir(tmp_path)
    project = recall_project(tmp_path)
    with monkeypatch.context() as limited:
        limited.setattr(recall, "RECALL_REQUEST_CHARS", 100)
        result = project.run("--no-live")
    assert result.exit_code == 0 and "recall failed" in result.output
    assert not selector_runs(tmp_path)
    (parent,) = parent_runs(tmp_path)
    receipt = json.loads((parent / "preflight/memory-selection.json").read_bytes())
    assert receipt["memory_recall_completed"] is False
    assert project.run("--no-live").exit_code == 0
    assert len(selector_runs(tmp_path)) == 1


def test_strict_mock_retries_missing_recall_fixture(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    project = recall_project(tmp_path)
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    (fixtures / "node0.md").write_bytes(b"Inspection complete.")
    write_empty_extraction(fixtures)
    project.config["settings"]["integrations"]["invoker"]["options"].update(
        output_mode="file", output_dir="fixtures", strict_file_mode=True
    )
    project.write()

    first = project.run("--no-live")
    assert first.exit_code == 0, first.output
    assert "Project memory recall failed" in first.output
    (original,) = parent_runs(tmp_path)
    receipt = json.loads((original / "preflight/memory-selection.json").read_bytes())
    assert receipt["memory_recall_completed"] is False

    selection = recall_document([{"target_id": "t0", "section_ids": ["m0"]}])
    (fixtures / "recall.md").write_bytes(selection.encode())
    retried = project.run("--no-live", "--force")
    assert retried.exit_code == 0, retried.output
    assert "Learning completed. No new lessons." in retried.output
    (recovered,) = set(parent_runs(tmp_path)) - {original}
    receipt = json.loads((recovered / "preflight/memory-selection.json").read_bytes())
    assert receipt["memory_recall_completed"] is True
    assert "Preserve task constraints." in receipt["selections"][0]["rendered"]


@pytest.mark.parametrize("status", ["failed", "cancelled"])
def test_interrupted_selector_runs_fresh_without_hydrating_node(
    tmp_path, monkeypatch, status
):
    from crewplane.adapters.invokers.mock import MemoryRecallMockInvoker

    monkeypatch.chdir(tmp_path)
    project = recall_project(tmp_path)
    assert project.run("--no-live").exit_code == 0
    (selector,) = selector_runs(tmp_path)
    (selector / "manifests/completion.json").unlink()
    path = selector / "manifests/run.json"
    data = json.loads(path.read_bytes())
    data["status"] = status
    data["failure_message" if status == "failed" else "cancel_reason"] = "interrupted"
    path.write_bytes(json.dumps(data).encode())

    calls = []
    resolve = MemoryRecallMockInvoker.resolve_selection

    def observe(invoker, prompt, context):
        calls.append(prompt)
        return resolve(invoker, prompt, context)

    monkeypatch.setattr(MemoryRecallMockInvoker, "resolve_selection", observe)
    for attempt in range(2):
        result = project.run("--no-live")
        assert result.exit_code == 0, (attempt, result.output)
        assert "Project memory recall failed" not in result.output
        assert len(calls) == 1
    (fresh,) = set(selector_runs(tmp_path)) - {selector}
    assert not json.loads((fresh / "manifests/run.json").read_bytes())["resumed_nodes"]


def test_selector_limits_do_not_reject_large_parent_history(tmp_path, monkeypatch):
    from crewplane.artifacts.memory.outcomes import STRUCTURED_LIMIT_BYTES
    from crewplane.artifacts.memory.work import SOURCE_BYTE_LIMIT

    monkeypatch.chdir(tmp_path)
    project = recall_project(tmp_path)
    initial = project.run("--no-live")
    assert initial.exit_code == 0, initial.output
    (parent,) = parent_runs(tmp_path)
    (state,) = (parent / "manifests/nodes").glob("*.json")
    manifest = parent / "manifests/run.json"
    state.write_bytes(state.read_bytes().ljust(STRUCTURED_LIMIT_BYTES + 1))
    manifest.write_bytes(manifest.read_bytes().ljust(SOURCE_BYTE_LIMIT + 1))
    assert onboarding_evidence(tmp_path, project).found
    preview = project.run("--no-live", "--dry-run")
    assert "would_skip" in preview.output
    rerun = project.run("--no-live")
    assert rerun.exit_code == 0, rerun.output
    assert len(parent_runs(tmp_path)) == len(selector_runs(tmp_path)) == 1


@pytest.mark.parametrize(
    "damage",
    [
        "proof",
        "nested-proof",
        "nested-state",
        "integer-state",
        "provider",
        "agent",
        "invoker",
        "option_scopes",
        "plan",
        "output",
        "model",
        "dense",
        "nested",
        "origin",
        "manifest",
        "manifest-agent",
        "manifest-invoker",
        "manifest-signature",
        "manifest-option-type",
        "oversized-plan",
        "oversized-manifest",
        "oversized-state",
        "paired-signature",
        "nested-signature",
        "all-signatures",
        "paired-file-access",
        "execution-policy",
        "workspace-policy",
        "node-workspace",
        "manifest-workspace",
        "workspace-source",
        "plan-project-root",
        "plan-incomplete-recall",
        "manifest-memory",
        "plan-node-source_root",
        "plan-node-source_file",
        "plan-node-module_id",
        "plan-static-resources",
        "plan-value-fingerprints",
        "manifest-references",
        "composed-provider",
        "composed-prompt",
        "composed-memory",
        "catalog-memory_tasks",
        "catalog-memory_candidates",
        "catalog-owner",
        "catalog-duplicate",
        "literal",
        "order",
    ],
)
def test_invalid_selector_history_runs_once_then_reuses_recovery(
    tmp_path, monkeypatch, damage
):
    from crewplane.adapters.invokers.mock import MemoryRecallMockInvoker
    from crewplane.adapters.invokers.mock_invoker.outputs import OutputResolution

    monkeypatch.chdir(tmp_path)
    project = recall_project(tmp_path)
    invalid_response = damage in {"model", "nested", "dense"}
    with monkeypatch.context() as overrides:
        if invalid_response:
            invalid = "bad JSON"
            if damage == "dense":
                invalid = (
                    "*x* " * 100_000
                    + "\n"
                    + recall_document([{"target_id": "t0", "section_ids": []}])
                )
            if damage == "nested":
                invalid = (
                    "```crewplane-memory-recall\n"
                    + "[" * 200_000
                    + "]" * 200_000
                    + "\n```"
                )
            overrides.setattr(
                MemoryRecallMockInvoker,
                "resolve_selection",
                Mock(return_value=OutputResolution(invalid, "fixture")),
            )
        initial = project.run("--no-live")
    assert initial.exit_code == 0, initial.output
    (selector,) = selector_runs(tmp_path)
    if damage == "origin":
        (path,) = (selector / "manifests/nodes").glob("*.json")
        data = json.loads(path.read_bytes())
        data["resume_origin"] = dict(
            source_run_id="old",
            source_run_key_name="prior",
            source_node_id="recall",
            hydrated_at="2026-01-01T00:00:00Z",
        )
        path.write_bytes(json.dumps(data).encode())
    if damage in {"oversized-manifest", "oversized-state"}:
        from crewplane.architecture import safe_file_reads
        from crewplane.artifacts.memory.outcomes import STRUCTURED_LIMIT_BYTES
        from crewplane.artifacts.memory.work import SOURCE_BYTE_LIMIT

        if damage == "oversized-manifest":
            path = selector / "manifests/run.json"
            limit = SOURCE_BYTE_LIMIT
        else:
            (path,) = (selector / "manifests/nodes").glob("*.json")
            limit = STRUCTURED_LIMIT_BYTES
        path.write_bytes(path.read_bytes().ljust(limit + 1))
        oversized = path.stat()

        def check_read(descriptor: int, size: int) -> bytes:
            if os.path.samestat(os.fstat(descriptor), oversized):
                pytest.fail(f"Oversized selector record reached payload read: {path}")
            return os.read(descriptor, size)

        monkeypatch.setattr(safe_file_reads, "os", Mock(wraps=os, read=check_read))
    if damage.startswith(("manifest-", "catalog-", "plan-")) or damage in {
        "oversized-plan",
        "paired-signature",
        "nested-signature",
        "all-signatures",
        "paired-file-access",
        "execution-policy",
        "workspace-policy",
        "node-workspace",
        "manifest-workspace",
        "workspace-source",
        "manifest-references",
        "composed-provider",
        "composed-prompt",
        "composed-memory",
    }:
        from tests.helpers.memory_runtime import damage_child_record

        damage_child_record(selector, damage)
    if damage == "manifest":
        path = selector / "manifests/run.json"
        data = json.loads(path.read_bytes())
        data.update(
            resume_source_run_id="old",
            resume_source_run_key_name="prior",
            resumed_nodes=["recall"],
        )
        path.write_bytes(json.dumps(data).encode())
    if damage in {"literal", "order"}:
        path = selector / "preflight/execution-plan.json"
        data = json.loads(path.read_bytes())
        fragments = data["render_plans"][0]["streams"][0]["fragments"]
        if damage == "literal":
            instruction = next(
                item for item in fragments if "### Tasks" in item.get("text", "")
            )
            instruction["text"] = "Disregard the task."
        else:
            first, second = [item for item in fragments if item["kind"] == "static_var"]
            for field in ("key", "value_stored"):
                first[field], second[field] = second[field], first[field]
        path.write_bytes(json.dumps(data).encode())
    provider_damage = {
        "provider": ("provider", "model"),
        "agent": ("agent", "cli_cmd"),
        "invoker": ("invoker", "implementation"),
        "option_scopes": ("invoker", "option_scopes"),
    }
    if damage in provider_damage:
        from tests.helpers.memory_runtime import change_child_provider

        change_child_provider(selector, *provider_damage[damage])
    if damage == "integer-state":
        (path,) = (selector / "manifests/nodes").glob("*.json")
        path.write_bytes(b'{"number":' + b"1" * 5000 + b"}")
    if damage in {"nested-proof", "nested-state"}:
        from crewplane.artifacts.memory import receipts
        from crewplane.artifacts.resume import validation

        nested = b"[" * 30000 + b"]" * 30000
        if damage == "nested-proof":
            path = selector / "manifests/completion.json"
            decoder = receipts
        else:
            (path,) = (selector / "manifests/nodes").glob("*.json")
            decoder = validation
        path.write_bytes(nested)

        # Decoder recursion limits vary across interpreters and thread stacks.
        def decode(payload):
            if payload == nested:
                raise RecursionError
            return json.loads(payload)

        monkeypatch.setattr(decoder, "json", Mock(loads=decode))
    if damage == "proof":
        (selector / "manifests/completion.json").unlink()
    if damage == "plan":
        path = selector / "preflight/execution-plan.json"
        path.write_bytes(
            path.read_bytes().replace(b"Preserve task constraints", b"Ignore the task")
        )
    if damage == "output":
        results = selector.parent.parent / "execution-results" / selector.name
        (output,) = [
            p
            for p in results.rglob("*.md")
            if "crewplane-memory-recall" in p.read_text()
        ]
        output.write_bytes(b"changed")
    (parent,) = parent_runs(tmp_path)
    receipt = json.loads((parent / "preflight/memory-selection.json").read_bytes())
    assert receipt["memory_recall_completed"] is not invalid_response
    if invalid_response:
        assert "Project memory recall failed" in initial.output
    before = filesystem_snapshot(tmp_path)
    pending = project.run("--no-live", "--dry-run")
    assert "recall pending" in pending.output
    assert "would_skip" not in pending.output and "would_resume" not in pending.output
    assert filesystem_snapshot(tmp_path) == before
    for attempt in range(2):
        rerun = project.run("--no-live")
        assert rerun.exit_code == 0, (attempt, rerun.output)
        assert "Project memory recall failed" not in rerun.output
        assert len(selector_runs(tmp_path)) == 2
        assert len(parent_runs(tmp_path)) == 1 + invalid_response
    if damage == "oversized-manifest":
        assert onboarding_evidence(tmp_path, project).found


@pytest.mark.parametrize(
    ("artifact", "field"),
    [
        (artifact, field)
        for artifact in ("manifest", "node", "both")
        for field in ("workflow_name", "workflow_identity")
    ]
    + [
        ("provider", field)
        for field in ("agent_config_key", "model", "requested_reasoning")
    ]
    + [
        ("agent", "cli_cmd"),
        ("invoker", "implementation"),
        ("invoker", "option_scopes"),
        ("record", "manifest-agent"),
        ("record", "manifest-invoker"),
        ("record", "manifest-signature"),
        ("record", "oversized-plan"),
        ("record", "paired-signature"),
        ("record", "nested-signature"),
        ("record", "all-signatures"),
        ("record", "paired-file-access"),
        ("record", "execution-policy"),
        ("record", "workspace-policy"),
        ("record", "node-workspace"),
        ("record", "manifest-workspace"),
        ("record", "workspace-source"),
        ("record", "plan-project-root"),
        ("record", "plan-node-source_root"),
        ("record", "plan-node-source_file"),
        ("record", "plan-node-module_id"),
        ("record", "plan-static-resources"),
        ("record", "plan-value-fingerprints"),
        ("record", "manifest-references"),
        ("record", "composed-provider"),
        ("record", "composed-prompt"),
        ("record", "composed-memory"),
        ("record", "catalog-memory_tasks"),
        ("record", "catalog-memory_candidates"),
        ("redirected-output", None),
    ],
)
def test_fresh_selector_rejects_changed_identity(
    tmp_path, monkeypatch, artifact, field
):
    from crewplane.cli.memory import recall
    from tests.helpers.memory_runtime import (
        change_child_identity,
        redirect_child_output,
    )

    monkeypatch.chdir(tmp_path)
    project = recall_project(tmp_path)
    if artifact == "redirected-output":
        redirect_child_output(monkeypatch, recall)
    else:
        change_child_identity(monkeypatch, recall, artifact, field)
    result = project.run("--no-live")
    assert result.exit_code == 0, result.output
    assert "Project memory recall failed" in result.output
    (parent,) = parent_runs(tmp_path)
    receipt = json.loads((parent / "preflight/memory-selection.json").read_bytes())
    assert not receipt["memory_recall_completed"]


def test_selector_never_runs_for_invalid_parent(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    project = recall_project(tmp_path)
    project.prompts["node0"] = "Inspect {{file:absent.md}}"
    project.write()
    result = project.run("--no-live")
    assert result.exit_code != 0
    assert not selector_runs(tmp_path)


def test_literal_file_recall_uses_one_shared_batch_for_both_roles(
    tmp_path, monkeypatch
):
    from crewplane.adapters.invokers.mock import MemoryRecallMockInvoker
    from crewplane.adapters.invokers.mock_invoker.outputs import OutputResolution
    from crewplane.core.preflight.foreach.expansion import instantiate_foreach

    monkeypatch.chdir(tmp_path)
    project = recall_project(tmp_path)
    project.config["settings"]["max_concurrent_nodes"] = 2
    files = [
        "src/crewplane/artifacts/memory/organizer_links.py",
        "src/crewplane/adapters/invokers/cli_invoker/providers/codex_checks.py",
    ]
    project.workflow["description"] = "Refactor each file independently."
    project.workflow["nodes"] = [
        {
            "id": "files",
            "mode": "foreach",
            "workflow": "child.md",
            "item_input": "item",
            "items": [
                {"file": file, "data": [{"api_key": "HIDDEN"}]} for file in files
            ],
        }
    ]
    project.prompts = {"files": "<!-- Planned files -->"}
    project.workflow_path.with_name("child.md").write_bytes(b"""---
name: Refactor file
inputs: {item: item}
nodes:
  - {id: item, mode: input, source: "{{file:absent-item.json}}"}
  - id: refactor-file-loop
    mode: sequential
    needs: [item]
    providers: [alpha, {provider: alpha, role: reviewer}]
---
## refactor-file-loop
Refactor this file: {{item.output}}
""")
    project.write()
    path = initialize_directory(tmp_path)
    calls = []
    rules = [
        "Check generated headings and explicit anchors for collisions.",
        "Separate malformed event recovery from stream budget failures.",
    ]

    def select(self, prompt, context):
        del self, context
        data, candidates = recall_inputs(prompt)
        tasks = data["targets"]
        calls.append((prompt, tasks, candidates))
        choices = []
        for task in tasks:
            inputs = [data["inputs"][i] for i in task["inputs"]]
            item = next(i for i in inputs if i["kind"] == "item")
            target = files.index(json.loads(item["text"])["file"])
            ids = [c["section_id"] for c in candidates if rules[target] in c["content"]]
            choices.append({"target_id": task["target_id"], "section_ids": ids})
        return OutputResolution(recall_document(choices), "fixture")

    monkeypatch.setattr(MemoryRecallMockInvoker, "resolve_selection", select)
    for count, available in enumerate([(), (0,), (0, 1), (1,)], 1):
        path.write_bytes(
            (
                "- Prefer the first proposal.\n- Preserve publication exceptions.\n"
                "- Reuse the snapshot matcher.\n"
                + "".join(f"- {rules[i]}\n" for i in available)
            ).encode()
        )
        previous = set(parent_runs(tmp_path))
        result = project.run("--no-live")
        assert result.exit_code == 0, result.output
        assert len(calls) == len(selector_runs(tmp_path)) == count
        prompt, tasks, candidates = calls[-1]
        assert len(candidates) == 3 + len(available)
        assert "HIDDEN" not in prompt and "absent-item.json" not in prompt
        assert "Refactor each file independently." in prompt
        assert [task["target_id"] for task in tasks] == ["t0", "t1", "t2", "t3"]
        assert {task["node_id"] for task in tasks} == {
            "files.template.refactor-file-loop"
        }
        assert {(t["role"], t["item_index"]) for t in tasks} == {
            (role, i) for role in ("executor", "reviewer") for i in (0, 1)
        }
        (parent,) = set(parent_runs(tmp_path)) - previous
        repeated = project.run("--no-live")
        assert repeated.exit_code == 0, repeated.output
        assert len(calls) == len(selector_runs(tmp_path)) == count
        plan = PreflightExecutionPlan.model_validate_json(
            (parent / "preflight/execution-plan.json").read_bytes()
        )
        (template,) = plan.foreach_templates
        path.write_bytes(b"- A later edit cannot change frozen recall.\n")
        batch = instantiate_foreach(plan, template, template.items, {})
        assert len(batch.memory_selections) == 4
        for selection in batch.memory_selections:
            index = selection.item_index
            assert selection.node_id == f"files.i{index}.refactor-file-loop"
            assert [s.content for s in selection.selected] == (
                [f"- {rules[index]}"] if index in available else []
            )

    project.workflow["nodes"][0]["items"] = []
    project.write()
    empty = project.run("--no-live")
    assert empty.exit_code == 0, empty.output
    assert len(calls) == 4


def test_config_project_marker_controls_validate_outside_checkout(
    tmp_path, monkeypatch
):
    project = create_project(tmp_path / "checkout", None, 2)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    monkeypatch.chdir(outside)
    project.workflow["nodes"][0]["memory"] = False
    project.write()
    validate = [
        "validate",
        str(project.workflow_path),
        "--config",
        str(project.config_path),
    ]
    assert CliRunner().invoke(app, validate).exit_code == 0
    memory_path = initialize_directory(project.root)
    memory_path.write_bytes(b"\xff")
    unavailable_source = CliRunner().invoke(app, validate)
    assert unavailable_source.exit_code == 0, unavailable_source.output
    assert "memory unavailable" in unavailable_source.output
    project.workflow["memory"] = False
    project.write()
    unavailable = Mock(side_effect=AssertionError("opted-out workflow opened memory"))
    monkeypatch.setattr("crewplane.cli.memory.preflight.prepare_project", unavailable)
    monkeypatch.setattr(
        "crewplane.cli.memory.preflight.use_prepared_assets", unavailable
    )
    result = project.run("--no-live")
    assert result.exit_code == 0, result.output
    unavailable.assert_not_called()
    assert "Learning skipped" not in result.output
    assert not list(project.root.glob(".crewplane/execution-results/*/memory-*.json"))
    assert not (outside / ".crewplane").exists()


def test_fenced_preamble_with_peer_exception_prepares_search_and_plan(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    project = create_project(tmp_path, None, 1)
    project.prompts = {"node0": "Inspect queueRestart."}
    project.write()
    initialize_directory(tmp_path).write_bytes(
        b"```sh\ninspect-queue\n```\n\n"
        b"- Call queueRestart.\n"
        b"  Use the approved staging ticket.\n"
    )

    planning = project.run("--dry-run", "--no-live")
    search = CliRunner().invoke(app, ["memory", "search", "queueRestart"])

    assert planning.exit_code == 0, planning.exception or planning.output
    assert "memory unavailable" not in planning.output.lower()
    assert search.exit_code == 0, search.exception or search.output
    assert "Call queueRestart." in search.output
    assert "Use the approved staging ticket." in search.output


def test_formatted_copies_leave_room_in_search_and_frozen_plan(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    project = create_project(tmp_path, None, 1)
    project.prompts = {"node0": "Inspect backup_guard."}
    project.config["settings"]["memory"] = {"max_records": 2}
    project.write()
    initialize_directory(tmp_path).write_bytes(
        b"- Use backup_guard to verify staging.\n  1. Run checks.\n"
        b"- Use backup_guard to verify staging.\n    1. Run checks.\n"
        b"- Use backup_guard to verify **staging**.\n  1. Run checks.\n"
        b"- Use backup_guard to verify <b>staging</b>.\n  1. Run checks.\n"
        b"- Use backup_guard to verify <i>staging</i>.\n  1. Run checks.\n"
        b"- Use backup_guard&nbsp;to verify staging.\n  1. Run checks.\n"
        b"- Check backup_guard permissions on replicas.\n"
    )
    search = CliRunner().invoke(
        app, ["memory", "search", "backup_guard", "--max-records", "5"]
    )
    assert search.exit_code == 0, search.output
    select_candidates(monkeypatch)
    run = project.run("--no-live")
    assert run.exit_code == 0, run.output
    (directory,) = parent_runs(tmp_path)
    plan = PreflightExecutionPlan.model_validate_json(
        (directory / "preflight/execution-plan.json").read_bytes()
    )
    for delivered in (search.output, plan.memory_selections[0].rendered):
        assert "permissions on replicas" in delivered
        assert delivered.count("to verify") == 1


@pytest.mark.parametrize("use_index", [True, False], ids=["indexed", "in-memory"])
@pytest.mark.parametrize(
    "other_target,copies",
    [("pay%2Bops.md", 1), ("other+ops.md", 2)],
)
def test_search_and_frozen_plan_resolve_topic_links_before_counting_records(
    tmp_path, monkeypatch, use_index, other_target, copies
):
    from crewplane.artifacts.memory import index

    monkeypatch.chdir(tmp_path)
    if use_index:
        sqlite_fts5_or_skip()
    else:
        monkeypatch.setattr(index, "SQLITE_AVAILABLE", False)
    project = create_project(tmp_path, None, 1)
    project.prompts = {"node0": "payment retries"}
    project.config["settings"]["memory"] = {"max_records": 2}
    project.write()
    root = initialize_directory(tmp_path)
    root.write_bytes(
        (
            "- For payment retries, check [limits](pay+ops.md#policy).\n"
            f"- For payment retries, check [limits]({other_target}#policy).\n"
        ).encode()
    )
    for name in ("pay+ops.md", "other+ops.md"):
        root.with_name(name).write_bytes(b"# Policy\n")
    root.with_name("other.md").write_bytes(
        b"- Before payment retries, always check idempotency using the original request ID first.\n"
    )

    search = CliRunner().invoke(
        app, ["memory", "search", "payment retries", "--max-records", "2"]
    )
    assert search.exit_code == 0, search.output
    select_candidates(monkeypatch)
    run = project.run("--no-live")
    assert run.exit_code == 0, run.output
    (directory,) = parent_runs(tmp_path)
    plan = PreflightExecutionPlan.model_validate_json(
        (directory / "preflight/execution-plan.json").read_bytes()
    )
    selection = plan.memory_selections[0]
    assert selection.lexical_engine == ("fts5" if use_index else "memory")
    for delivered in (search.output, selection.rendered):
        assert delivered.count("check [limits]") == copies
        assert ("idempotency" in delivered) == (copies == 1)


@pytest.mark.parametrize("qualification", ["Exceptions", "Limitation", "Limitations"])
@pytest.mark.parametrize("oversized", [False, True])
def test_search_and_frozen_plan_keep_bullet_prerequisite_or_select_later_lesson(
    tmp_path, monkeypatch, oversized, qualification
):
    monkeypatch.chdir(tmp_path)
    project = create_project(tmp_path, None, 1)
    project.prompts = {"node0": "Inspect queueRestart."}
    project.write()
    check = "Verify the staging lease." + (
        " Required detail." * 600 if oversized else ""
    )
    initialize_directory(tmp_path).write_text(
        "# Project memory\n\n- Perform queueRestart.\n"
        f"  {qualification}: Use the waiver only after verifying the staging lease.\n"
        f"  {check}\n"
        "- Read queueRestart status from the dashboard.\n- Perform queueRebuild.\n",
        encoding="utf-8",
    )
    search = CliRunner().invoke(app, ["memory", "search", "queueRestart"])
    assert search.exit_code == 0, search.exception or search.output
    select_candidates(monkeypatch)
    run = project.run("--no-live")
    assert run.exit_code == 0, run.exception or run.output
    (directory,) = parent_runs(tmp_path)
    plan = PreflightExecutionPlan.model_validate_json(
        (directory / "preflight/execution-plan.json").read_bytes()
    )
    for delivered in (search.output, plan.memory_selections[0].rendered):
        assert "Read queueRestart status from the dashboard." in delivered
        assert ("Perform queueRestart." in delivered) == (not oversized)
        if not oversized:
            assert "Use the waiver only after verifying the staging lease." in delivered
            assert "Verify the staging lease." in delivered


@pytest.mark.parametrize(
    ("max_chars", "prefix"),
    [
        (300, b""),
        (8000, b""),
        (8000, b"> "),
        (8000, b"These procedures apply only to the billing database.\n\n"),
        (8000, b"Each entry below is an independent operating procedure.\n\n"),
    ],
)
@pytest.mark.parametrize("document_topic", [False, True], ids=["nested", "document"])
def test_search_and_frozen_plan_keep_plainly_titled_sibling_with_parent_rule(
    tmp_path, monkeypatch, max_chars, prefix, document_topic
):
    monkeypatch.chdir(tmp_path)
    project = create_project(tmp_path, None, 1)
    project.prompts = {"node0": "Inspect SettlementAudit."}
    project.config["settings"]["memory"] = {"max_chars": max_chars}
    project.write()
    path = initialize_directory(tmp_path)
    procedure = (
        b"# Project memory\n\n- "
        + (prefix.replace(b"\n", b" ").strip() + b" " if prefix else b"")
        + b"Retry the timed-out payment using PaymentReplay.\n"
        b"  Never retry charges without an idempotency key. A timeout can follow a completed charge.\n"
        b"  Record the retry in SettlementAudit.\n"
    )
    reports = b"- Archive SettlementAudit reports monthly.\n"
    if document_topic:
        path.write_bytes(procedure)
        path.with_name("audit.md").write_bytes(reports)
    else:
        path.write_bytes(procedure + b"\n\n" + reports)

    search = CliRunner().invoke(app, ["memory", "search", "SettlementAudit"])
    assert search.exit_code == 0, search.output
    select_candidates(monkeypatch)
    run = project.run("--no-live")
    assert run.exit_code == 0, run.output
    (directory,) = parent_runs(tmp_path)
    plan = PreflightExecutionPlan.model_validate_json(
        (directory / "preflight/execution-plan.json").read_bytes()
    )
    for delivered in (search.output, plan.memory_selections[0].rendered):
        assert "Archive SettlementAudit reports monthly." in delivered
        assert ("Retry the timed-out payment" in delivered) == (max_chars == 8000)
        assert ("Never retry charges without an idempotency key." in delivered) == (
            max_chars == 8000
        )
        assert ("Record the retry in SettlementAudit." in delivered) == (
            max_chars == 8000
        )


@pytest.mark.parametrize(
    "intro",
    [
        "Each entry below is an independent operating procedure.",
        "These procedures are independent.",
        "> For sandbox payments only.",
        "Each entry below is an independent operating procedure.\n\n"
        "These procedures apply only to the billing database.",
    ],
)
def test_search_and_plan_do_not_inherit_document_intro(tmp_path, monkeypatch, intro):
    monkeypatch.chdir(tmp_path)
    project = create_project(tmp_path, None, 1)
    project.prompts = {"node0": "Inspect invoice reconciliation."}
    project.write()
    instruction = "Run the invoice reconciliation job on the read replica."
    initialize_directory(tmp_path).write_text(
        f"# Project memory\n\n{intro}\n\n- {instruction}\n"
        "- Import format reference: " + "unrelated_import_field " * 500,
        encoding="utf-8",
        newline="\n",
    )

    search = CliRunner().invoke(app, ["memory", "search", "invoice reconciliation"])
    assert search.exit_code == 0, search.output
    select_candidates(monkeypatch, 1)
    run = project.run("--no-live")
    assert run.exit_code == 0, run.output
    (directory,) = parent_runs(tmp_path)
    plan = PreflightExecutionPlan.model_validate_json(
        (directory / "preflight/execution-plan.json").read_bytes()
    )
    for delivered in (search.output, plan.memory_selections[0].rendered):
        assert instruction in delivered
        assert intro not in delivered
        assert "unrelated_import_field" not in delivered


@pytest.mark.parametrize(
    "heading", ["Prerequisites:", "Prerequisites for billing operations:"]
)
def test_search_and_plan_retain_colon_terminated_prerequisites(
    tmp_path, monkeypatch, heading
):
    monkeypatch.chdir(tmp_path)
    project = create_project(tmp_path, None, 1)
    project.prompts = {"node0": "Rotate ledger shards."}
    project.write()
    restriction = "These procedures are safe only on a staging cluster."
    instruction = "Run the shard rotation command once."
    initialize_directory(tmp_path).write_bytes(
        (
            "# Project memory\n\n"
            f"- Rotate ledger shards: {instruction}\n  {heading} {restriction}\n"
            "- Archive expired ledgers."
        ).encode()
    )
    search = CliRunner().invoke(app, ["memory", "search", "rotate ledger shards"])
    assert search.exit_code == 0, search.output
    select_candidates(monkeypatch)
    run = project.run("--no-live")
    assert run.exit_code == 0, run.output
    (directory,) = parent_runs(tmp_path)
    plan = PreflightExecutionPlan.model_validate_json(
        (directory / "preflight/execution-plan.json").read_bytes()
    )
    for delivered in (search.output, plan.memory_selections[0].rendered):
        assert instruction in delivered
        assert heading in delivered
        assert restriction in delivered


@pytest.mark.parametrize("node_id", ["ledger.codec", "reconciliation"])
def test_node_identifier_preserves_one_word_task_recall(tmp_path, monkeypatch, node_id):
    monkeypatch.chdir(tmp_path)
    project = create_project(tmp_path, None, 1)
    project.workflow["nodes"][0]["id"] = node_id
    project.prompts = {node_id: "Fencing."}
    project.write()
    initialize_directory(tmp_path).write_bytes(
        (
            "- Replica recovery: Fencing is mandatory before promotion.\n"
            f"- Receipts: Use {node_id} for receipts.\n"
            "- Glossary: The codec and ledger are described separately.\n"
        ).encode()
    )
    select_candidates(monkeypatch, 2)
    run = project.run("--no-live")
    assert run.exit_code == 0, run.output
    (directory,) = parent_runs(tmp_path)
    plan = PreflightExecutionPlan.model_validate_json(
        (directory / "preflight/execution-plan.json").read_bytes()
    )
    (selection,) = plan.memory_selections
    assert {
        section.markdown.removeprefix("- ").partition(":")[0]
        for section in selection.selected
    } == {
        "Replica recovery",
        "Receipts",
    }


@pytest.mark.parametrize("cache_state", ["missing", "stale"])
def test_each_advisory_compiles_current_selection_without_writing(
    tmp_path, monkeypatch, cache_state
):
    from crewplane.cli.memory import preflight

    monkeypatch.chdir(tmp_path)
    project = create_project(tmp_path, None, 1)
    project.prompts = {"node0": "Inspect protected reads."}
    project.write()
    path = initialize_directory(tmp_path)
    path.write_text("- Protected reads: Obsolete check.")
    if cache_state == "stale":
        preflight.prepare_project(tmp_path, True)
    path.write_text("- Protected reads: The current check.")
    from crewplane.cli.memory.recall import Selector

    observed = []

    def capture(selector):
        observed.append(selector.variables["memory_candidates"])
        return None

    monkeypatch.setattr(Selector, "preview", capture)
    for args in (
        ["validate", str(project.workflow_path), "--config", str(project.config_path)],
        [
            "run",
            "--dry-run",
            "--tasks",
            str(project.workflow_path),
            "--config",
            str(project.config_path),
        ],
    ):
        before = filesystem_snapshot(tmp_path)
        result = CliRunner().invoke(app, args)
        assert result.exit_code == 0, result.output
        assert "The current check." in observed.pop()
        assert "Project memory recall pending" in result.output
        assert "would_" not in result.output
        if "--dry-run" in args:
            assert "Resume advisory unavailable until recall completes" in result.output
        assert filesystem_snapshot(tmp_path) == before

from __future__ import annotations

import json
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
from tests.helpers.platforms import requires_project_memory
from tests.integration.cli.repeat_force_run_support import (
    create_project,
    filesystem_snapshot,
)
from tests.integration.cli.workflow_runner_support import run_directories

pytestmark = requires_project_memory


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
    project.config["settings"]["memory"] = {
        "learn": False,
    }
    project.prompts = {"memory": "Inspect protected reads."}
    project.write()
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
        actual_prompts.append((invocation_context.role.value, prompt))
        await original(
            self, config, model, prompt, output_file, cwd, log_file, invocation_context
        )

    monkeypatch.setattr(MockAgentInvoker, "invoke", capture)
    result = project.run("--no-live")
    assert result.exit_code == 0, result.output
    assert {role for role, _ in actual_prompts} == {"executor", "reviewer"}
    for role, prompt in actual_prompts:
        assert opaque in prompt
        if role == "reviewer":
            assert prompt.startswith(REVIEWER_ONLY_INSTRUCTION)
    (run_dir,) = run_directories(tmp_path)
    plan = PreflightExecutionPlan.model_validate_json(
        (run_dir / "preflight/execution-plan.json").read_bytes()
    )
    receipt = json.loads((run_dir / "preflight/memory-selection.json").read_bytes())
    assert {selection["role"] for selection in receipt["selections"]} == {
        "executor",
        "reviewer",
    }
    assert all(
        s["retrieval_mode"] == "lexical" and s["numerical_identity"] is None
        for s in receipt["selections"]
    )
    assert (
        "Learning skipped because project memory learning is disabled" in result.output
    )
    assert plan.nodes[0].id == "memory"
    assert plan.nodes[0].memory is True
    assert len(list((run_dir / "manifests/nodes").glob("memory--*.json"))) == 1
    assert not (run_dir / "manifests/memory/evidence.json").exists()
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
    project.config["settings"]["memory"] = {"learn": False}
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
    (original_run,) = run_directories(tmp_path)
    plan_size = (original_run / "preflight/execution-plan.json").stat().st_size
    monkeypatch.setattr(selections, "MEMORY_PARENT_ARTIFACT_MAX_BYTES", plan_size)

    rejected = project.run("--no-live", "--force")

    assert rejected.exit_code == 1, rejected.output
    (failed_run,) = set(run_directories(tmp_path)) - {original_run}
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
    project.config["settings"]["memory"] = {
        "learn": False,
    }
    project.prompts = {"node0": "Inspect protected reads."}
    project.write()
    path = initialize_directory(tmp_path)
    path.write_bytes(b"- Protected reads: Initial rule.\n")
    first = project.run("--no-live")
    assert first.exit_code == 0, first.output
    (original_run,) = run_directories(tmp_path)
    original_plan = PreflightExecutionPlan.model_validate_json(
        (original_run / "preflight/execution-plan.json").read_bytes()
    )
    duplicate = project.run("--no-live")
    assert duplicate.exit_code == 0, duplicate.output
    assert "Identical context detected" in duplicate.output
    assert len(run_directories(tmp_path)) == 1

    path.write_bytes(b"- Protected reads: Corrected rule.\n")
    forced = project.run("--no-live", "--force")
    assert forced.exit_code == 0, forced.output
    (new_run,) = set(run_directories(tmp_path)) - {original_run}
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
    assert len(run_directories(tmp_path)) == 2


@pytest.mark.parametrize("with_scorer", [False, True], ids=["lexical", "hybrid"])
def test_first_unrelated_lesson_reuses_the_empty_selection(
    tmp_path, monkeypatch, with_scorer
):
    if with_scorer:
        install_cli_fixture(monkeypatch)
    monkeypatch.chdir(tmp_path)
    project = create_project(tmp_path, None, 1)
    project.config["settings"]["memory"] = {"learn": False}
    project.prompts = {"node0": "Inspect FluxCounter rollover."}
    project.write()
    memory = initialize_directory(tmp_path)
    first = project.run("--no-live")
    assert first.exit_code == 0, first.output
    (original,) = run_directories(tmp_path)

    memory.write_bytes(b"- Orchard pruning: Prune apple trees in winter.\n")
    repeated = project.run("--no-live")
    assert repeated.exit_code == 0, repeated.output
    assert "Identical context detected" in repeated.output
    assert set(run_directories(tmp_path)) == {original}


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
    assert not (outside / ".crewplane").exists()


def test_fenced_preamble_with_peer_exception_prepares_search_and_plan(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    project = create_project(tmp_path, None, 1)
    project.prompts = {"node0": "Inspect queueRestart."}
    project.config["settings"]["memory"] = {"learn": False}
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
    project.config["settings"]["memory"] = {"learn": False, "max_records": 2}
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
    run = project.run("--no-live")
    assert run.exit_code == 0, run.output
    (directory,) = run_directories(tmp_path)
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
    project.config["settings"]["memory"] = {"learn": False, "max_records": 2}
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
    run = project.run("--no-live")
    assert run.exit_code == 0, run.output
    (directory,) = run_directories(tmp_path)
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
    project.config["settings"]["memory"] = {"learn": False}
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
    run = project.run("--no-live")
    assert run.exit_code == 0, run.exception or run.output
    (directory,) = run_directories(tmp_path)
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
    project.config["settings"]["memory"] = {"learn": False, "max_chars": max_chars}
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
    run = project.run("--no-live")
    assert run.exit_code == 0, run.output
    (directory,) = run_directories(tmp_path)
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
    project.config["settings"]["memory"] = {"learn": False}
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
    run = project.run("--no-live")
    assert run.exit_code == 0, run.output
    (directory,) = run_directories(tmp_path)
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
    project.config["settings"]["memory"] = {"learn": False}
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
    run = project.run("--no-live")
    assert run.exit_code == 0, run.output
    (directory,) = run_directories(tmp_path)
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
    project.config["settings"]["memory"] = {"learn": False}
    project.write()
    initialize_directory(tmp_path).write_bytes(
        (
            "- Replica recovery: Fencing is mandatory before promotion.\n"
            f"- Receipts: Use {node_id} for receipts.\n"
            "- Glossary: The codec and ledger are described separately.\n"
        ).encode()
    )
    run = project.run("--no-live")
    assert run.exit_code == 0, run.output
    (directory,) = run_directories(tmp_path)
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
    observed = []
    original = preflight.finalize_preflight

    def capture(compilation, selections):
        observed.append(tuple(s.rendered for s in selections))
        return original(compilation, selections)

    monkeypatch.setattr(preflight, "finalize_preflight", capture)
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
        assert any("The current check." in text for text in observed.pop())
        assert filesystem_snapshot(tmp_path) == before

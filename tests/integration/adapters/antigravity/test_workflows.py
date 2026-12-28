import asyncio
import json
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
import typer

from crewplane.cli.run.execution import execute_workflow_run
from crewplane.core.config import TokenPricing
from crewplane.core.review_contract import render_no_findings_review_contract
from crewplane.core.workflow.models import ProviderSpec, WorkflowPlan
from tests.helpers.antigravity import calls, configured_provider
from tests.helpers.cli_provider import provider_source, quiet_console
from tests.helpers.platforms import requires_posix, requires_workspace_support
from tests.helpers.workspace_workflow_runner import workspace_project

pytestmark = requires_posix


def run(root, config, source, force=False):
    source = replace(source, root_workflow_path=root / "workflow.task.md")
    asyncio.run(
        execute_workflow_run(
            config, source, force, True, quiet_console(), project_root=root
        )
    )


def manifests(root):
    return [
        json.loads(path.read_bytes())
        for path in sorted(
            (root / ".crewplane/execution-stages").glob("*/manifests/run.json")
        )
    ]


def test_two_node_publication_usage_reuse_force_and_model_change(tmp_path):
    config = configured_provider(tmp_path)
    config.agents["local"].pricing = TokenPricing(
        input=1.0, cached_input=0.1, output=2.0
    )
    source = provider_source("workflow-slug", downstream=True)
    source.workflow.nodes[0].providers[0].reasoning = "high"
    with patch("crewplane.artifacts.directory_manager.datetime") as clock:
        clock.now.side_effect = [
            datetime(2026, 12, 26) + timedelta(seconds=i) for i in range(20)
        ]
        run(tmp_path, config, source)
        upstream, downstream = calls(tmp_path)
        assert upstream["argv"][:4] == ["--model", "workflow-slug", "--effort", "high"]
        assert downstream["argv"][:2] == ["--model", "agent-slug"]
        assert "Completed review." in downstream["prompt"]
        assert (
            "step_update" not in downstream["prompt"]
            and "quota reached" not in downstream["prompt"]
        )
        verify_publication(tmp_path)
        run(tmp_path, config, source)
        assert len(calls(tmp_path)) == 2 and len(manifests(tmp_path)) == 1
        run(tmp_path, config, source, force=True)
        assert len(calls(tmp_path)) == 4
        source.workflow.nodes[0].providers[0].model = "new-model"
        run(tmp_path, config, source)
    assert len(calls(tmp_path)) == 6
    first, forced, changed = manifests(tmp_path)
    assert (
        first["workflow_signature"]
        == forced["workflow_signature"]
        != changed["workflow_signature"]
    )


def verify_publication(root):
    (stage,) = (root / ".crewplane/execution-stages").iterdir()
    (results,) = (root / ".crewplane/execution-results").iterdir()
    assert manifests(root)[0]["status"] == "succeeded"
    assert len(list((stage / "manifests/nodes").glob("*.json"))) == 2
    for node in ("upstream", "downstream"):
        assert "Completed review." in (results / f"{node}-result.md").read_text()
        (log,) = (stage / node / "logs").rglob("*.log")
        assert "quota reached in tool output" in log.read_text()
    events = [
        json.loads(line)
        for line in (stage / "logs/events.ndjson").read_bytes().splitlines()
    ]
    finished = [
        event for event in events if event["event_type"] == "invocation_finished"
    ]
    assert len(finished) == 2
    for event in finished:
        assert event["provider_usage_report_count"] == 1
        assert event["configured_cost_usd"] == pytest.approx(
            (10 + 3 * 0.1 + 4 * 2) / 1_000_000
        )
        assert event["invocation_cost_confidence"] == "full"
        assert event["provider_tokens"] == {
            "input": 13,
            "cached_input": 3,
            "output": 4,
            "reasoning": 2,
            "total": 14,
            "cache_write": None,
        }


def test_partial_upstream_blocks_downstream(tmp_path):
    config = configured_provider(tmp_path)
    config.agents["local"].environment["AGY_TEST_SCENARIO"] = "partial"
    with pytest.raises((RuntimeError, typer.Exit)):
        run(tmp_path, config, provider_source(downstream=True))
    assert len(calls(tmp_path)) == 1
    assert manifests(tmp_path)[0]["status"] == "failed"
    assert not list((tmp_path / ".crewplane/execution-results").glob("*/*-result.md"))


def test_reviewer_receives_answer_and_returns_structured_review(tmp_path):
    config = configured_provider(tmp_path)
    config.settings.sequential_consensus_on_exhaustion = "fatal"
    config.agents["local"].environment["AGY_TEST_REVIEW"] = (
        render_no_findings_review_contract()
    )
    source = provider_source()
    node = source.workflow.nodes[0]
    node.depth = node.audit_rounds = 1
    node.providers.append(ProviderSpec(provider="local", role="reviewer"))
    run(tmp_path, config, source)
    _, review = calls(tmp_path)
    assert "You are acting only as a reviewer." in review["prompt"]
    assert "Completed review." in review["prompt"]
    assert manifests(tmp_path)[0]["status"] == "succeeded"


@requires_workspace_support
@pytest.mark.parametrize("kind", ["snapshot", "worktree"])
def test_managed_working_directory(tmp_path, isolated_git, kind):
    project = workspace_project(tmp_path, isolated_git)
    config = configured_provider(tmp_path)
    config.settings.workspace.enabled = True
    config.settings.workspace.cache_root = str(tmp_path / "cache")
    config.settings.workspace.cleanup_on_success = False
    source = provider_source()
    workflow = WorkflowPlan(
        name="managed",
        worktrees={"selected": {"kind": kind}},
        nodes=source.workflow.nodes,
    )
    run(project, config, replace(source, workflow=workflow))
    (call,) = calls(tmp_path)
    cwd = Path(call["cwd"])
    assert cwd != project and (cwd / "src/app.txt").read_text() == "base application\n"
    assert call["agent_env"] == "synthetic"

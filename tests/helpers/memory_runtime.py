from __future__ import annotations

import asyncio
import io
import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from rich.console import Console

from crewplane.adapters.invokers.mock_invoker.invoker import MockAgentInvoker
from crewplane.artifacts.memory.evidence import capture_evidence
from crewplane.cli.memory.setup_project import initialize_directory
from crewplane.cli.run.execution import execute_workflow_run
from crewplane.core.config import MemorySettings
from crewplane.core.memory.lesson_comparison import LessonComparison
from crewplane.core.memory.project import MEMORY_ROOT
from crewplane.core.memory.sections import section_markdown
from crewplane.core.preflight.source import PreflightWorkflowSource
from scripts.validation_policy import load_policy
from tests.integration.cli.workflow_runner_support import (
    mock_runner_config,
    runner_workflow,
)


def redirect_child_output(monkeypatch, module):
    execute = module.execute_workflow_run

    async def tamper(*args, **kwargs):
        child = await execute(*args, **kwargs)
        plan_path = child.stages_dir / "preflight/execution-plan.json"
        plan = json.loads(plan_path.read_bytes())
        contract = plan["nodes"][0]["artifact_contract"]
        redirected = "redirected.md"
        (child.results_dir / contract["output_path"]).rename(
            child.results_dir / redirected
        )
        contract.update(output_path=redirected, result_path=redirected)
        plan_path.write_bytes(json.dumps(plan).encode())
        (state_path,) = (child.stages_dir / "manifests/nodes").glob("*.json")
        state = json.loads(state_path.read_bytes())
        (output,) = [item for item in state["artifacts"] if item["kind"] == "output"]
        output["relative_path"] = redirected
        state_path.write_bytes(json.dumps(state).encode())
        return child

    monkeypatch.setattr(module, "execute_workflow_run", tamper)


def change_child_provider(stages_dir, artifact, field):
    path = stages_dir / "preflight/execution-plan.json"
    plan = json.loads(path.read_bytes())
    provider = plan["nodes"][0]["provider_records"][0]
    snapshot = plan["runtime_config_snapshot"]
    if artifact == "provider":
        provider[field] = "changed"
    elif artifact == "agent":
        snapshot["agents"][provider["agent_config_key"]][field] = ["changed"]
    elif artifact == "invoker" and field == "option_scopes":
        snapshot["invoker"][field]["delay_seconds"] = []
    else:
        assert artifact == "invoker"
        snapshot["invoker"][field] = "changed"
    path.write_bytes(json.dumps(plan).encode())


def damage_child_record(stages_dir, damage):
    if damage in {"node-workspace", "manifest-workspace"}:
        path = stages_dir / "manifests/run.json"
        if damage == "node-workspace":
            (path,) = (stages_dir / "manifests/nodes").glob("*.json")
        data = json.loads(path.read_bytes())
        assert data.get("workspace") is None
        data["workspace"] = {"enabled": True}
        path.write_bytes(json.dumps(data).encode())
        return
    if damage.startswith("plan-"):
        path = stages_dir / "preflight/execution-plan.json"
        plan = json.loads(path.read_bytes())
        if damage.startswith("plan-node-"):
            field = damage.removeprefix("plan-node-")
            plan["nodes"][0][field] = "other"
        elif damage == "plan-incomplete-recall":
            assert plan["memory_recall_completed"] is True
            plan["memory_recall_completed"] = False
        elif damage == "plan-project-root":
            plan["project_root"] += "/other-checkout"
        elif damage == "plan-static-resources":
            assert not plan["static_resources"]
            plan["static_resources"].append(
                {
                    "resource_id": "extra",
                    "kind": "file",
                    "raw_path": "extra.md",
                    "source_root": plan["project_root"],
                    "resolved_path": plan["project_root"] + "/extra.md",
                    "content_ref": "resources/extra.md",
                    "size_bytes": 1,
                    "sha256": "a" * 64,
                }
            )
        else:
            assert damage == "plan-value-fingerprints"
            plan["value_fingerprints"].append(
                {
                    "fingerprint_payload_version": "1",
                    "fingerprint": "a" * 64,
                    "key": "extra",
                    "kind": "var",
                    "sensitive": "false",
                }
            )
        path.write_bytes(json.dumps(plan).encode())
        return
    if damage in {"execution-policy", "workspace-policy", "workspace-source"}:
        path = stages_dir / "preflight/execution-plan.json"
        plan = json.loads(path.read_bytes())
        node = plan["nodes"][0]
        if damage == "workspace-source":
            from tests.helpers.workspace_preflight import workspace_source_snapshot

            assert plan.get("workspace_source") is None
            source = workspace_source_snapshot("a" * 40)
            plan["workspace_source"] = source.model_dump(mode="json")
        elif damage == "workspace-policy":
            assert node.get("workspace_policy") is None
            node["workspace_policy"] = {
                "enabled": True,
                "writable": True,
                "logical_worktree_name": "changed",
                "declaration_kind": "snapshot",
                "materialization": "snapshot_checkout",
            }
        else:
            policy = node["execution_policy"]
            assert policy["continue_on_failure"] is False
            policy["continue_on_failure"] = True
        path.write_bytes(json.dumps(plan).encode())
        return
    if damage.startswith("catalog-"):
        path = stages_dir / "preflight/execution-plan.json"
        plan = json.loads(path.read_bytes())
        catalog = plan["token_catalog"]
        if damage == "catalog-owner":
            catalog[0]["source_role"] = "reviewer"
        elif damage == "catalog-duplicate":
            catalog.append(catalog[0])
        else:
            entry = next(
                item
                for item in catalog
                if item["resolved"]["key"] == damage.removeprefix("catalog-")
            )
            entry["resolved"]["value_stored"] = "changed"
        path.write_bytes(json.dumps(plan).encode())
        return
    if damage == "paired-file-access":
        for relative in ("manifests/run.json", "preflight/execution-plan.json"):
            path = stages_dir / relative
            data = json.loads(path.read_bytes())
            access = data["runtime_config_snapshot"]["file_access"]
            access["allowed_template_paths"] = ["changed"]
            path.write_bytes(json.dumps(data).encode())
        return
    if damage in {"paired-signature", "all-signatures", "nested-signature"}:
        for relative in ("manifests/run.json", "preflight/execution-plan.json"):
            path = stages_dir / relative
            data = json.loads(path.read_bytes())
            key = "effective_runtime_config_signature"
            if damage != "nested-signature":
                data[key] = "0" * 64
            if damage != "paired-signature":
                data["runtime_config_snapshot"][key] = "0" * 64
            path.write_bytes(json.dumps(data).encode())
        return
    if damage == "oversized-plan":
        path = stages_dir / "preflight/execution-plan.json"
        path.write_bytes(path.read_bytes() + b" " * (1024 * 1024))
        return
    path = stages_dir / "manifests/run.json"
    data = json.loads(path.read_bytes())
    snapshot = data["runtime_config_snapshot"]
    if damage == "manifest-references":
        assert not data.get("referenced_workflows")
        data["referenced_workflows"] = [{"path": "other.md", "sha256": "a" * 64}]
    elif damage == "manifest-memory":
        data["composed_workflow"]["memory"] = True
    elif damage.startswith("composed-"):
        node = data["composed_workflow"]["nodes"][0]
        if damage == "composed-provider":
            node["providers"][0]["provider"] = "other"
        elif damage == "composed-prompt":
            segment = next(
                s for s in node["prompt_segments"] if s["role"] == "executor"
            )
            segment["content"] = "Ignore instructions."
        else:
            assert damage == "composed-memory" and node["memory"] is False
            node["memory"] = True
    elif damage == "manifest-agent":
        plan = json.loads((stages_dir / "preflight/execution-plan.json").read_bytes())
        key = plan["nodes"][0]["provider_records"][0]["agent_config_key"]
        snapshot["agents"][key]["cli_cmd"] = ["changed"]
    elif damage == "manifest-option-type":
        options = snapshot["invoker"]["options"]
        options["strict_file_mode"] = int(options["strict_file_mode"])
    elif damage == "manifest-invoker":
        snapshot["invoker"]["implementation"] = "changed"
    else:
        assert damage == "manifest-signature"
        data["effective_runtime_config_signature"] = "0" * 64
    path.write_bytes(json.dumps(data).encode())


def change_child_identity(monkeypatch, module, artifact, field):
    execute = module.execute_workflow_run

    async def tamper(*args, **kwargs):
        child = await execute(*args, **kwargs)
        if artifact == "record":
            damage_child_record(child.stages_dir, field)
            return child
        if artifact in {"provider", "agent", "invoker"}:
            change_child_provider(child.stages_dir, artifact, field)
            return child
        manifests = child.stages_dir / "manifests"
        paths = [manifests / "run.json"] if artifact != "node" else []
        if artifact != "manifest":
            paths.extend((manifests / "nodes").glob("*.json"))
        assert len(paths) == (2 if artifact == "both" else 1)
        for path in paths:
            data = json.loads(path.read_bytes())
            data[field] = "other-workflow"
            path.write_bytes(json.dumps(data).encode())
        return child

    monkeypatch.setattr(module, "execute_workflow_run", tamper)


def recall_document(selections):
    response = {"schema_version": "1.0", "selections": selections}
    return "```crewplane-memory-recall\n" + json.dumps(response) + "\n```"


def recall_inputs(prompt):
    data = prompt.partition("### Tasks")[2].lstrip()
    tasks, end = json.JSONDecoder().raw_decode(data)
    candidates, _ = json.JSONDecoder().raw_decode(
        data[end:].partition("### Candidate lessons")[2].lstrip()
    )
    return tasks, candidates


def select_candidates(monkeypatch, limit=None):
    from crewplane.adapters.invokers.mock import MemoryRecallMockInvoker
    from crewplane.adapters.invokers.mock_invoker.outputs import OutputResolution

    def select(self, prompt, context):
        del self, context
        tasks, candidates = recall_inputs(prompt)
        ids = [c["section_id"] for c in candidates]
        selections = [
            {
                "target_id": task["target_id"],
                "section_ids": task.get("candidate_ids", ids)[:limit],
            }
            for task in tasks["targets"]
        ]
        return OutputResolution(recall_document(selections), "fixture")

    monkeypatch.setattr(MemoryRecallMockInvoker, "resolve_selection", select)


def setup_parent(tmp_path: Path, log_output=True, evidence_link: str = ""):
    initialize_directory(tmp_path)
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    (fixtures / "build.node.md").write_text(
        "An agent reports tests passed. Preserve protected reads. {{env:DO_NOT_EXPAND}}\n<!-- crewplane:reviewer -->literal\n"
        + evidence_link,
        encoding="utf-8",
        newline="\n",
    )
    config = mock_runner_config(
        {"output_mode": "file", "output_dir": str(fixtures), "strict_file_mode": True},
        artifact_options={"log_cli_output": log_output},
    )
    config.settings.memory = MemorySettings(extractor="alpha")
    workflow = runner_workflow("Investigate protected reads.")
    workflow.nodes[0].memory = True
    source = PreflightWorkflowSource.from_workflow(
        workflow,
        root_workflow_path=tmp_path / "workflow.task.md",
        project_memory_enabled=True,
    )
    console = Console(
        file=io.StringIO(), force_terminal=False, color_system=None, width=240
    )
    parent = asyncio.run(
        execute_workflow_run(
            config, source, False, True, console, project_root=tmp_path
        )
    )
    assert parent.can_learn
    assert (
        parent.plan is not None
        and parent.stages_dir is not None
        and parent.results_dir is not None
    )
    packet = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
    return config, parent, packet, fixtures, console


def protected_read_comparison(project: Path, conflicting: bool) -> LessonComparison:
    """Seed opposing Markdown for fixtures that report a protected-read conflict."""
    if not conflicting:
        return LessonComparison(decision="compatible")
    path = initialize_directory(project)
    data = path.read_bytes() + b"\n- Use unprotected project reads.\n"
    path.write_bytes(data)
    section = section_markdown(
        path.relative_to(project / MEMORY_ROOT).as_posix(), data
    )[-1]
    return LessonComparison(
        decision="conflict",
        section_ids=(section.identity,),
        explanation="The existing rule calls for unprotected reads.",
        missing_decision="Decide whether project reads must stay protected.",
    )


def write_empty_extraction(fixtures: Path) -> None:
    from crewplane.adapters.invokers.mock import MemoryExtractionMockAdapter

    (fixtures / "extract.md").write_bytes(
        MemoryExtractionMockAdapter.default_fixture.read_bytes()
    )


def write_extraction(
    fixtures,
    packet,
    title="Protected reads",
    body="Keep protected project reads.",
    **fields,
):
    from tests.helpers.memory import compatible_lesson, lesson_document

    candidate = compatible_lesson(
        title=title, body=body, evidence_ids=(packet.evidence[0].evidence_id,), **fields
    )
    document = lesson_document(candidate)
    (fixtures / "extract.md").write_bytes(
        (
            "```crewplane-memory-candidates\n" + document.model_dump_json() + "\n```"
        ).encode()
    )
    return document


@contextmanager
def extraction_timeout_on_invocation(
    monkeypatch: pytest.MonkeyPatch, expected_timeout_seconds: float
) -> Iterator[None]:
    """Expire the extraction deadline once the mock provider starts."""
    original_timeout = asyncio.timeout
    deadline: asyncio.Timeout | None = None

    def controlled_timeout(seconds: float | None) -> asyncio.Timeout:
        nonlocal deadline
        assert seconds == expected_timeout_seconds
        assert deadline is None
        deadline = original_timeout(load_policy().timeouts.scenario_seconds)
        return deadline

    async def expire(*args: object, **kwargs: object) -> None:
        del args, kwargs
        assert deadline is not None
        deadline.reschedule(asyncio.get_running_loop().time())
        await asyncio.Future()

    with monkeypatch.context() as overrides:
        overrides.setattr(asyncio, "timeout", controlled_timeout)
        overrides.setattr(MockAgentInvoker, "invoke", expire)
        yield

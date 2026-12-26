import asyncio
import copy
import importlib
import sys
from dataclasses import replace

import pytest

from crewplane.adapters.invokers.cli import CliInvokerAdapter
from crewplane.adapters.invokers.cli_invoker.capabilities import CAPABILITIES
from crewplane.architecture.errors import AdapterContractError
from crewplane.bootstrap import build_runtime_components, build_runtime_config_snapshot
from crewplane.cli.run.invoker_preflight import collect_invoker_availability_diagnostics
from crewplane.cli.run.preflight import compile_workflow_preview
from crewplane.core.config import AgentConfig
from tests.helpers.cli_provider import (
    FIXTURE_PACKAGE,
    expose_distribution,
    fixture_options,
    provider_config,
    provider_source,
    quiet_console,
)
from tests.helpers.observability import topology_from_workflow
from tests.helpers.platforms import requires_project_memory


@pytest.fixture
def plugin(tmp_path, monkeypatch):
    metadata = expose_distribution(
        monkeypatch, tmp_path, FIXTURE_PACKAGE, "crewplane-fixture-provider", "1.2.3"
    )
    return importlib.import_module("crewplane_fixture_provider"), metadata


def config_for():
    return provider_config(
        AgentConfig(
            cli_cmd=[sys.executable], provider_kind="fixture", default_model="text"
        ),
        fixture_options(),
    )


def preview_for(config, root, model=None, availability=False):
    return compile_workflow_preview(
        config,
        provider_source(model),
        quiet_console(),
        True,
        "read_only",
        project_root=root,
        check_cli_availability=availability,
    )


def test_authored_and_supplied_canonical_construction_preserve_identity(
    plugin, tmp_path
):
    module, metadata = plugin
    config = config_for()
    snapshot = build_runtime_config_snapshot(
        config, quiet_console(), True, project_root=tmp_path
    )
    canonical = copy.deepcopy(snapshot.invoker_options)
    for options in (None, canonical):
        components = build_runtime_components(
            config,
            topology_from_workflow(provider_source().workflow),
            tmp_path / "state",
            tmp_path,
            quiet_console(),
            True,
            invoker_options=options,
        )
        assert (
            components.base_invoker.log_presentation_for(config.agents["local"]).profile
            == "generic"
        )
    metadata.write_text("Name: crewplane-fixture-provider\nVersion: 2.0\n")
    with pytest.raises(ValueError, match="version mismatch"):
        build_runtime_components(
            config,
            topology_from_workflow(provider_source().workflow),
            tmp_path / "state",
            tmp_path,
            quiet_console(),
            True,
            invoker_options=canonical,
        )
    assert snapshot.invoker_options == canonical
    assert module.FIXTURE.provider_kind not in CAPABILITIES


@requires_project_memory
@pytest.mark.parametrize("log_cli_output", [False, True])
@pytest.mark.parametrize("mode", ["focused", "broad", "overflow"])
def test_codex_command_checks_reach_memory_without_raw_diagnostics(
    tmp_path, log_cli_output, mode
):
    import json
    from pathlib import Path

    from crewplane.artifacts.memory.evidence import capture_evidence
    from crewplane.artifacts.memory.reports import read_outcome
    from crewplane.cli.memory.learning import learn_from_run
    from crewplane.cli.run.execution import execute_workflow_run
    from crewplane.core.preflight.source import PreflightWorkflowSource
    from tests.helpers.memory import (
        compatible_lesson,
        initialize_memory,
        lesson_document,
    )

    memory = initialize_memory(tmp_path)
    answer = tmp_path / "extract.md"
    script = Path(__file__).resolve().parents[2] / "fixtures/providers/codex_checks.py"
    config = provider_config(
        AgentConfig(
            cli_cmd=[
                sys.executable,
                str(script),
                str(answer),
                mode,
            ],
            provider_kind="codex",
            default_model="model",
        ),
        {},
    )
    config.settings.integrations.artifacts.options["log_cli_output"] = log_cli_output
    config.settings.memory.extractor = "local"
    workflow = provider_source().workflow
    workflow.nodes[0].memory = True
    source = PreflightWorkflowSource.from_workflow(
        workflow,
        root_workflow_path=tmp_path / "work.task.md",
        project_memory_enabled=True,
    )
    parent = asyncio.run(
        execute_workflow_run(
            config, source, False, True, quiet_console(), project_root=tmp_path
        )
    )
    packet = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
    agent, first, last, *rechecks = packet.evidence
    assert agent.excerpt == "Corrected prerequisite validation. Ran test_prerequisites."
    assert agent.attempt == first.attempt == last.attempt == 1
    assert first.kind == last.kind == "captured_check"
    assert first.quote_spans == last.quote_spans == ()

    failure = json.loads(first.excerpt)
    assert failure["failed"] == 16
    assert failure["incomplete"] and failure["targets"] == []
    passing = json.loads(last.excerpt)
    assert passing["passed"] == (48 if mode == "broad" else 1)
    assert passing["targets"] == ["test_prerequisites"]
    assert failure["target_sha256"] is None
    assert passing["target_sha256"] and not passing["incomplete"]
    assert agent.check_capture_incomplete is (mode == "broad")
    if mode == "overflow":
        (recheck,) = rechecks
        failed = json.loads(recheck.excerpt)
        assert failed["failed"] == 1 and failed["incomplete"]
        assert failed["targets"] == [f"test_{i}" for i in range(8)]
        assert failed["target_sha256"] is None
    else:
        assert not rechecks
    assert "private-" not in packet.model_dump_json()
    assert "pytest tests/" not in packet.model_dump_json()
    assert "check capture incomplete" in " ".join(packet.omissions)
    lesson = compatible_lesson(
        title="Prerequisites",
        body="Validate prerequisites in visible Markdown text.",
        basis="demonstrated_fix",
        evidence_ids=(agent.evidence_id,),
        required_checks=(
            {"answer_id": agent.evidence_id, "target": "test_prerequisites"},
        ),
    )
    document = lesson_document(lesson)
    answer.write_bytes(
        f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
    )
    outcome = asyncio.run(learn_from_run(config, parent, quiet_console()))
    prompt = answer.with_suffix(".prompt").read_text()
    assert packet.answer_input() in prompt
    assert first.evidence_id not in prompt and last.evidence_id not in prompt
    assert "private-diagnostic" not in prompt
    focused = mode == "focused"
    assert outcome.counts()["saved_count"] == int(focused)
    receipt = read_outcome(parent.results_dir)
    assert receipt.proposals[0].evidence == (agent.binding(),)
    assert receipt.evidence_omissions == packet.omissions
    assert (lesson.body in memory.read_text()) is focused
    for secret in ("private-", "pytest tests/", "aggregated_output", "test_private"):
        assert secret not in receipt.model_dump_json()


def test_invoker_maps_are_isolated_and_bound_at_construction(plugin, monkeypatch):
    module, _ = plugin
    config = config_for()
    adapter = CliInvokerAdapter()
    canonical = adapter.canonicalize_options("cli", "cli", fixture_options()).options
    first = adapter.create_invoker(config, canonical)
    monkeypatch.setattr(module, "FIXTURE", module.ALTERNATE)
    second = adapter.create_invoker(config, canonical)
    assert first.log_presentation_for(config.agents["local"]).profile == "generic"
    assert second.log_presentation_for(config.agents["local"]).profile == "alternate"
    assert "fixture" not in CAPABILITIES


def test_unused_unknown_agents_fail_preview_and_construction(plugin, tmp_path):
    del plugin
    config = config_for()
    config.agents["unused"] = AgentConfig(cli_cmd=["echo"], provider_kind="unknown")
    preview = preview_for(config, tmp_path)
    assert preview.has_errors()
    assert any(
        "Agent 'unused'" in diagnostic.message for diagnostic in preview.diagnostics
    )
    canonical = build_runtime_config_snapshot(
        config, quiet_console(), True, project_root=tmp_path
    ).invoker_options
    with pytest.raises(ValueError, match="unused"):
        CliInvokerAdapter().create_invoker(config, canonical)


def test_canonicalization_and_request_preview_never_probe_or_allocate(
    plugin, tmp_path, monkeypatch
):
    module, _ = plugin

    async def probe(request):
        raise AssertionError(f"unexpected probe: {request}")

    monkeypatch.setattr(
        module, "FIXTURE", replace(module.FIXTURE, check_availability=probe)
    )
    config = config_for()
    snapshot = build_runtime_config_snapshot(
        config, quiet_console(), True, project_root=tmp_path
    )
    assert snapshot.invoker_options["providers"]["fixture"]["version"] == "1.2.3"
    assert not preview_for(config, tmp_path).has_errors()
    assert not (tmp_path / ".crewplane").exists()


@pytest.mark.parametrize("invalid", ["sync", "result"])
def test_availability_callback_result_contract(plugin, tmp_path, monkeypatch, invalid):
    module, _ = plugin

    def sync(request):
        del request

    async def wrong_result(request):
        del request
        return "invalid"

    monkeypatch.setattr(
        module,
        "FIXTURE",
        replace(
            module.FIXTURE,
            check_availability=sync if invalid == "sync" else wrong_result,
        ),
    )
    with pytest.raises(AdapterContractError, match="check_availability must return"):
        preview_for(config_for(), tmp_path, availability=True)


def test_sync_and_async_preflight_use_exact_effective_requests(
    plugin, tmp_path, monkeypatch
):
    module, _ = plugin
    models = []

    async def probe(request):
        models.append(request.model)

    monkeypatch.setattr(
        module, "FIXTURE", replace(module.FIXTURE, check_availability=probe)
    )
    config = config_for()
    assert not preview_for(config, tmp_path, availability=True).has_errors()
    canonical = build_runtime_config_snapshot(
        config, quiet_console(), True, project_root=tmp_path
    ).invoker_options
    diagnostics = asyncio.run(
        collect_invoker_availability_diagnostics(
            provider_source("override").workflow, config, tmp_path, canonical
        )
    )
    assert diagnostics.errors == ()
    assert models == ["text", "override"]
    assert not (tmp_path / ".crewplane").exists()


def test_invalid_requests_and_missing_executables_skip_callbacks(
    plugin, tmp_path, monkeypatch
):
    module, _ = plugin

    async def probe(request):
        raise AssertionError(f"unexpected probe: {request}")

    monkeypatch.setattr(
        module, "FIXTURE", replace(module.FIXTURE, check_availability=probe)
    )
    config = config_for()
    config.agents["local"].cli_cmd = ["nonexistent-fixture-provider"]
    assert preview_for(config, tmp_path, availability=True).has_errors()
    source = provider_source()
    source.workflow.nodes[0].providers[0].reasoning = "high"
    config.agents["local"].cli_cmd = [sys.executable]
    canonical = build_runtime_config_snapshot(
        config, quiet_console(), True, project_root=tmp_path
    ).invoker_options
    result = asyncio.run(
        collect_invoker_availability_diagnostics(
            source.workflow, config, tmp_path, canonical
        )
    )
    assert any("reasoning" in error for error in result.errors)

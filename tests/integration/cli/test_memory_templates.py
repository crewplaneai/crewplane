import io
import json
import os
import sys
from importlib.resources import files
from pathlib import Path

import pytest
import yaml
from rich.console import Console
from typer.testing import CliRunner

from crewplane.cli.app import app
from crewplane.cli.memory.children import child_config, child_source
from crewplane.cli.run.preflight import compile_workflow_preview
from crewplane.cli.templates import discover_workflow_library_assets
from crewplane.core.config import AgentConfig, IntegrationSpec
from tests.helpers.memory import initialize_memory, lesson_document
from tests.helpers.platforms import requires_project_memory
from tests.helpers.project_memory import memory_config
from tests.integration.cli.repeat_force_run_support import (
    create_project,
    filesystem_snapshot,
)


@requires_project_memory
def test_codex_extractor_requests_high_independently_of_parent_effort(
    tmp_path, monkeypatch
):
    project = create_project(tmp_path, count=None, node_count=1)
    monkeypatch.chdir(tmp_path)
    initialize_memory(tmp_path)
    response = (
        "```crewplane-memory-candidates\n"
        + lesson_document().model_dump_json()
        + "\n```"
    )
    script = tmp_path / "provider.py"
    script.write_text(
        "import json, sys\nfrom pathlib import Path\n"
        "sys.stdin.buffer.read()\n"
        "with Path('commands.jsonl').open('a', encoding='utf-8') as log:\n"
        "    print(json.dumps(sys.argv[1:]), file=log)\n"
        "output = Path(sys.argv[sys.argv.index('--output-last-message') + 1])\n"
        f"output.write_text({response!r}, encoding='utf-8')\n",
        encoding="utf-8",
        newline="\n",
    )
    project.config["agents"]["alpha"] = {
        "cli_cmd": [sys.executable, str(script)],
        "provider_kind": "codex",
    }
    project.config["settings"]["integrations"]["invoker"] = {"implementation": "cli"}
    project.workflow["nodes"][0].update(
        mode="parallel",
        memory=True,
        providers=[{"provider": "alpha", "reasoning": "max"}],
    )
    project.write()

    result = project.run("--no-live")

    assert result.exit_code == 0, result.output
    assert "Learning completed. No new lessons." in result.output
    commands = [
        json.loads(line)
        for line in (tmp_path / "commands.jsonl").read_text().splitlines()
    ]
    assert [
        [arg for arg in cmd if arg.startswith("model_reasoning_effort=")]
        for cmd in commands
    ] == [['model_reasoning_effort="max"'], ['model_reasoning_effort="high"']]


@pytest.mark.parametrize(
    ("invoker", "kind", "args", "expected"),
    [
        ("cli", "claude", [], "high"),
        ("cli", "codex", ["-c", 'model_reasoning_effort="low"'], None),
        ("cli", "claude", ["--settings", "claude.json"], None),
        ("cli", "generic", [], None),
        ("mock", "codex", [], None),
    ],
)
def test_extraction_reasoning_respects_the_configured_agent(
    tmp_path, monkeypatch, invoker, kind, args, expected
):
    monkeypatch.delenv("CLAUDE_CODE_EFFORT_LEVEL", raising=False)
    (tmp_path / "claude.json").write_bytes(b'{"effortLevel":"low"}')
    config = memory_config()
    config.settings.integrations.invoker = IntegrationSpec(implementation=invoker)
    config.agents["learner"] = AgentConfig(
        cli_cmd=[kind], provider_kind=kind, extra_args=args
    )

    source = child_source(config, "learner", tmp_path, "extraction")

    assert source.workflow.nodes[0].providers[0].reasoning == expected


@pytest.mark.skipif(
    not Path("/dev/fd").is_dir(), reason="Requires file descriptor paths"
)
def test_default_reasoning_leaves_streamed_claude_settings_for_the_provider(tmp_path):
    config = memory_config()
    config.settings.integrations.invoker = IntegrationSpec(implementation="cli")
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as reader:
        with os.fdopen(write_fd, "wb") as writer:
            writer.write(b"{}")
        config.agents["learner"] = AgentConfig(
            cli_cmd=["claude"],
            provider_kind="claude",
            extra_args=["--settings", f"/dev/fd/{reader.fileno()}"],
        )

        source = child_source(config, "learner", tmp_path, "extraction")

        assert source.workflow.nodes[0].providers[0].reasoning is None
        assert reader.read() == b"{}"


@pytest.mark.parametrize("purpose", ["extraction", "recall"])
def test_internal_memory_resource_is_readable_compiled_and_not_scaffolded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, purpose
) -> None:
    resource = files("crewplane").joinpath(
        f"resources/workflows/memory-{purpose}.task.md"
    )
    keys = (
        ("memory_evidence", "memory_context")
        if purpose == "extraction"
        else ("memory_tasks", "memory_candidates")
    )
    assert all(
        "{{var:" + key + "}}" in resource.read_text(encoding="utf-8") for key in keys
    )
    assert all(
        f"memory-{purpose}" not in str(path)
        for path in discover_workflow_library_assets()
    )
    monkeypatch.chdir(tmp_path)
    initialized = CliRunner().invoke(app, ["init"])
    assert initialized.exit_code == 0, initialized.output
    assert not files("crewplane").joinpath("example_templates/internal").is_dir()
    assert not list(
        (tmp_path / ".crewplane/workflows").rglob(f"memory-{purpose}.task.md")
    )
    assert not (tmp_path / ".crewplane/memory").exists()
    assert not (tmp_path / ".crewplane-memory").exists()
    config = memory_config()
    source = child_source(config, "alpha", tmp_path, purpose)
    assert source.workflow.memory is False
    assert source.workflow.nodes[0].providers[0].provider == "alpha"
    assert source.workflow.nodes[0].memory is False
    assert len(source.workflow.nodes) == 1
    assert source.workflow.nodes[0].mode == "parallel"
    assert source.workflow.repeat_force_run_count is None
    evidence = "Retained {{env:NEVER_READ}}\n<!-- crewplane:reviewer -->\nopaque"
    child = child_config(config, purpose)
    assert not child.settings.memory.enabled
    assert config.settings.memory.enabled
    preview = compile_workflow_preview(
        child,
        source,
        Console(file=io.StringIO()),
        True,
        "read_only",
        tmp_path,
        runtime_variables={keys[0]: evidence, keys[1]: "[]"},
    )
    assert not preview.has_errors(), preview.diagnostics
    assert preview.memory_selections == []
    assert any(
        fragment.value_stored == evidence
        for stream in preview.render_plans[0].streams
        for fragment in stream.fragments
    )


@requires_project_memory
def test_starter_mock_learning_report_opens_with_printed_artifact_key(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    for command in (["init"], ["memory", "init"]):
        initialized = runner.invoke(app, command)
        assert initialized.exit_code == 0, initialized.output

    config_path = tmp_path / ".crewplane/config.yml"
    config = yaml.safe_load(config_path.read_bytes())
    config["settings"]["integrations"]["invoker"]["options"].update(
        delay_seconds=0, observation_delay_seconds=0
    )
    config_path.write_bytes(yaml.safe_dump(config).encode())
    result = runner.invoke(app, ["run", "--no-live"])
    assert result.exit_code == 0, result.output
    key = next(
        line.removeprefix("Artifact key: ").strip()
        for line in result.output.splitlines()
        if line.startswith("Artifact key: ")
    )
    config["settings"]["memory"] = {"enabled": False}
    config_path.write_bytes(yaml.safe_dump(config).encode())
    before = filesystem_snapshot(tmp_path)
    report = runner.invoke(app, ["memory", "report", "--run", key])
    assert report.exit_code == 0, report.output
    assert "Learning completed. No new lessons." in report.output
    assert filesystem_snapshot(tmp_path) == before
    receipt = json.loads(
        (
            tmp_path / ".crewplane/execution-results" / key / "memory-learning.json"
        ).read_bytes()
    )
    assert receipt["extraction_status"] == "succeeded"
    assert receipt["proposals"] == []


@requires_project_memory
def test_public_opt_in_example_requires_explicit_setup_and_advisory_stays_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    assert runner.invoke(app, ["init"]).exit_code == 0
    config_path = tmp_path / ".crewplane/config.yml"
    config = yaml.safe_load(config_path.read_bytes())
    for name in ("codex", "claude"):
        config["agents"][name] = dict(config["agents"]["mock"])
    config["settings"]["memory"] = {"extractor": "mock"}
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8", newline="\n")
    workflow = (
        tmp_path
        / ".crewplane/workflows/example-templates/project-memory-example.task.md"
    )
    missing = runner.invoke(app, ["validate", str(workflow)])
    assert missing.exit_code == 0, missing.output
    assert "memory unavailable" in missing.output.lower()
    assert not (tmp_path / ".crewplane/memory").exists()
    initialize_memory(tmp_path)
    before = filesystem_snapshot(tmp_path)
    for args in (
        ["validate", str(workflow)],
        ["run", "--dry-run", "--tasks", str(workflow)],
    ):
        result = runner.invoke(app, args)
        assert result.exit_code == 0, result.output
        assert filesystem_snapshot(tmp_path) == before

from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from crewplane.cli.app import app
from crewplane.version import SCHEMA_VERSION
from tests.helpers.antigravity import calls, configured_provider
from tests.helpers.platforms import requires_posix

pytestmark = requires_posix


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "workflow.task.md").write_text(
        f'---\nschema_version: "{SCHEMA_VERSION}"\nname: agy\n'
        "nodes:\n  - id: answer\n    mode: sequential\n"
        "    providers: [{provider: local, model: custom, reasoning: native}]\n"
        "---\n## answer\nHello\n",
        encoding="utf-8",
        newline="\n",
    )
    return configured_provider(tmp_path)


def invoke(config, *args):
    Path("config.yml").write_text(
        yaml.safe_dump(config.model_dump(mode="json", exclude_defaults=True)),
        encoding="utf-8",
        newline="\n",
    )
    workflow = (
        ["workflow.task.md"]
        if args[0] == "validate"
        else ["--tasks", "workflow.task.md"]
    )
    return CliRunner().invoke(app, [*args, "--config", "config.yml", *workflow])


def assert_no_execution(root):
    assert not (root / "calls.jsonl").exists()
    assert not (root / ".crewplane/execution-stages").exists()
    assert not (root / ".crewplane/execution-results").exists()


@pytest.mark.parametrize("issue", ["none", "missing", "auth", "failed"])
def test_read_only_routes_do_not_query_accounts_or_models(project, tmp_path, issue):
    agent = project.agents["local"]
    agent.environment["AGY_TEST_SCENARIO"] = issue
    if issue == "missing":
        agent.cli_cmd = ["missing-agy-executable"]
    validation = invoke(project, "validate")
    assert validation.exit_code == int(issue == "missing"), validation.output
    if issue == "missing":
        assert "missing-agy-executable" in validation.output
    preview = invoke(project, "run", "--dry-run", "--no-live")
    assert preview.exit_code == 0, preview.output
    assert_no_execution(tmp_path)
    result = invoke(project, "run", "--no-live")
    assert result.exit_code == int(issue != "none"), result.output
    if issue == "missing":
        assert not (tmp_path / "calls.jsonl").exists()
        assert list(
            (tmp_path / ".crewplane/execution-stages").glob(
                "*/preflight/diagnostics.json"
            )
        )
        return
    (call,) = calls(tmp_path)
    assert call["argv"][:4] == ["--model", "custom", "--effort", "native"]
    if issue == "auth":
        assert "agy login" in result.output
    if issue == "failed":
        assert "Invalid model or effort" in result.output


@pytest.mark.parametrize(
    ("issue", "expected"),
    [
        ("reserved", "reserved built-in identifier"),
        ("transport", "Antigravity requires stdin"),
        ("args", "Unsupported Antigravity"),
    ],
)
def test_structural_errors_block_every_route(project, tmp_path, issue, expected):
    agent = project.agents["local"]
    if issue == "reserved":
        project.settings.integrations.invoker.options = {
            "providers": {
                "antigravity": {
                    "implementation": "crewplane_ollama:OLLAMA",
                    "distribution": "crewplane-ollama",
                }
            }
        }
    elif issue == "transport":
        agent.prompt_transport = "argv"
        agent.prompt_transport_arg = "-p"
    else:
        agent.extra_args = ["--model=other"]
    for args in (["validate"], ["run", "--dry-run"], ["run", "--no-live"]):
        result = invoke(project, *args)
        assert result.exit_code == 1 and expected in " ".join(result.output.split()), (
            result.output
        )
        if args != ["run", "--no-live"]:
            assert_no_execution(tmp_path)
    assert not (tmp_path / "calls.jsonl").exists()
    assert list(
        (tmp_path / ".crewplane/execution-stages").glob("*/preflight/diagnostics.json")
    )

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from crewplane.cli.app import app
from tests.helpers.memory import initialize_memory
from tests.helpers.platforms import requires_project_memory, symlink_or_skip

pytestmark = requires_project_memory


def test_search_reports_dangling_config(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    initialize_memory(tmp_path)
    assert runner.invoke(app, ["memory", "search", "restore"]).exit_code == 0
    symlink_or_skip(tmp_path / ".crewplane/config.yml", tmp_path / "missing.yml")
    result = runner.invoke(app, ["memory", "search", "restore"])
    assert result.exit_code == 1
    assert "config.yml" in result.output


def test_search_rejects_oversized_project_config(tmp_path: Path, monkeypatch):
    from crewplane.cli.memory.setup_project import CONFIG_LIMIT

    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    initialize_memory(tmp_path)
    config = tmp_path / ".crewplane/config.yml"
    config.write_bytes(b"version: '1.0'\nagents: {}\n#" + b"x" * CONFIG_LIMIT)
    result = runner.invoke(app, ["memory", "search", "restore"])
    assert result.exit_code == 1
    assert "read limit" in result.output

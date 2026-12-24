"""Doctor inspects local bytes without numerical imports or persistent writes."""

import asyncio
import builtins
import socket
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from crewplane.cli.app import app
from crewplane.cli.memory import setup
from tests.helpers.memory import initialize_memory
from tests.helpers.memory_asset_profile import (
    install_fixture_runtime,
    write_release_bundle,
)
from tests.helpers.platforms import requires_project_memory
from tests.integration.cli.repeat_force_run_support import filesystem_snapshot

pytestmark = requires_project_memory


def test_plain_init_and_doctor_work_without_agent_config_or_executor(
    tmp_path, monkeypatch
):
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setattr(
        asyncio.BaseEventLoop,
        "run_in_executor",
        Mock(side_effect=RuntimeError("Event-loop executor unavailable")),
    )
    runner = CliRunner()
    initialized = runner.invoke(app, ["memory", "init"])
    assert initialized.exit_code == 0, initialized.exception
    assert (root / ".crewplane/memory/MEMORY.md").is_file()
    assert not (root / ".crewplane/config.yml").exists()
    before = filesystem_snapshot(tmp_path)
    result = runner.invoke(app, ["memory", "doctor"])
    assert result.exit_code == 0, result.output
    assert "Project memory: enabled" in result.output
    assert "Canonical Markdown: ready" in result.output
    assert filesystem_snapshot(tmp_path) == before


@pytest.mark.parametrize(
    "arguments,exit_code",
    [(["doctor"], 0), (["init"], 1), (["search", "protected reads"], 1)],
)
def test_disabled_memory_commands_leave_project_untouched(
    tmp_path, monkeypatch, arguments, exit_code
):
    monkeypatch.chdir(tmp_path)
    state = tmp_path / ".crewplane"
    (state / "memory").mkdir(parents=True)
    (state / "memory/MEMORY.md").write_bytes(b"\xff")
    (state / "config.yml").write_bytes(b"settings: {memory: {enabled: false}}\n")
    before = filesystem_snapshot(tmp_path)
    result = CliRunner().invoke(app, ["memory", *arguments])
    assert result.exit_code == exit_code, result.output
    assert "disabled" in result.output
    assert "settings.memory.enabled" in result.output
    assert filesystem_snapshot(tmp_path) == before


def test_doctor_reports_lexical_readiness_when_semantic_cache_overlaps_project(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "crewplane.artifacts.memory.asset_installation.workspace_cache_root",
        Mock(return_value=tmp_path / ".cache"),
    )
    initialize_memory(tmp_path)
    before = filesystem_snapshot(tmp_path)

    result = CliRunner().invoke(app, ["memory", "doctor"])

    assert "Canonical Markdown: ready. Lexical retrieval available." in result.output
    assert "Memory cache must be outside the project" in result.output
    assert filesystem_snapshot(tmp_path) == before


def test_doctor_missing_release_is_read_only_and_reports_default_mode(
    tmp_path, monkeypatch
):
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.setattr(
        "crewplane.artifacts.memory.asset_profile.files",
        Mock(return_value=tmp_path / "missing"),
    )
    monkeypatch.chdir(root)
    before = filesystem_snapshot(tmp_path)
    result = CliRunner().invoke(app, ["memory", "doctor"])
    assert result.exit_code == 0, result.output
    assert "Project memory: disabled" in result.output
    assert "lacks the authenticated memory release profile" in result.output
    assert filesystem_snapshot(tmp_path) == before


def test_doctor_reports_current_sectioning_error_without_writing(tmp_path, monkeypatch):
    initialize_memory(tmp_path)
    path = tmp_path / ".crewplane/memory/MEMORY.md"
    path.write_text("- " + "*x* " * 100_000)
    monkeypatch.chdir(tmp_path)
    before = filesystem_snapshot(tmp_path)
    result = CliRunner().invoke(app, ["memory", "doctor"])
    assert result.exit_code == 0, result.output
    assert "per-file" in result.output
    assert "Canonical Markdown: ready" not in result.output
    assert filesystem_snapshot(tmp_path) == before


def test_init_checks_existing_markdown_before_announcing_readiness(
    tmp_path, monkeypatch
):
    initialize_memory(tmp_path)
    path = tmp_path / ".crewplane/memory/MEMORY.md"
    path.write_text("- " + "*x* " * 100_000)
    monkeypatch.chdir(tmp_path)
    before = filesystem_snapshot(tmp_path)
    result = CliRunner().invoke(app, ["memory", "init"])
    assert result.exit_code != 0
    assert "per-file" in result.output
    assert "Project memory ready" not in result.output
    assert filesystem_snapshot(tmp_path) == before


@pytest.mark.parametrize("state", ["missing", "ready", "corrupt", "unsafe-root"])
def test_doctor_reports_actual_installation_and_effective_assets_without_imports(
    tmp_path, monkeypatch, state
):
    root, cache, bundle = (tmp_path / name for name in ("project", "cache", "bundle"))
    profile = write_release_bundle(bundle, matching_interpreter=True)
    root.mkdir()
    monkeypatch.setattr(
        "crewplane.artifacts.memory.asset_installation.workspace_cache_root",
        Mock(return_value=cache),
    )
    cache = cache / "memory"
    monkeypatch.chdir(root)
    monkeypatch.setattr(setup, "resolve_release_profile", lambda: profile)

    async def provision(generation, runtime, deadline):
        del deadline
        install_fixture_runtime(generation, runtime)
        return generation / "runtime/bin/python"

    async def verify(*args):
        del args
        return None

    monkeypatch.setattr(setup, "provision_runtime", provision)
    monkeypatch.setattr(setup, "verify_runtime", verify)
    runner = CliRunner()
    if state in {"ready", "corrupt"}:
        result = runner.invoke(
            app, ["memory", "init", "--yes", "--from-dir", str(bundle)]
        )
        assert result.exit_code == 0, result.output
    if state == "corrupt":
        asset = next(cache.glob("*/generations/*/encoder/model.onnx_data"))
        asset.write_bytes(b"bad!")
    if state == "unsafe-root":
        (root / ".crewplane").mkdir()
        (root / ".crewplane/memory").touch()
    original_import = builtins.__import__

    def restricted_import(name, *args, **kwargs):
        assert name.split(".")[0] not in {
            "onnx",
            "onnxruntime",
            "numpy",
            "tokenizers",
            "torch",
            "transformers",
        }
        return original_import(name, *args, **kwargs)

    def no_network(*args, **kwargs):
        del args, kwargs
        pytest.fail("Doctor attempted network access")

    monkeypatch.setattr(builtins, "__import__", restricted_import)
    monkeypatch.setattr(socket, "create_connection", no_network)
    before = filesystem_snapshot(tmp_path)
    result = runner.invoke(app, ["memory", "doctor"])
    assert result.exit_code == 0, result.output
    assert (
        f"Project memory: {'disabled' if state == 'missing' else 'enabled'}"
        in result.output
    )
    expected = "missing" if state == "unsafe-root" else state
    assert f"Installation: {expected}" in result.output
    assert "Backend: lexical\n" in result.output
    assert "crewplane memory init" in result.output
    if state == "unsafe-root":
        assert "Canonical Markdown unavailable" in result.output
    assert filesystem_snapshot(tmp_path) == before

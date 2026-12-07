from __future__ import annotations

import pytest
from typer.testing import CliRunner

from crewplane.cli.app import app
from crewplane.core.memory.candidates import LessonProposal
from tests.helpers.hybrid_memory import install_cli_fixture
from tests.helpers.memory import initialize_memory
from tests.helpers.platforms import requires_project_memory, symlink_or_skip


@pytest.mark.parametrize(
    "config",
    [
        b"version: '1.0'\nagents: {}\nsettings: {memory: {max_records: private-marker}}\n",
        b"version: '1.0'\nagents: {alpha: [private-marker}\n",
    ],
)
def test_config_diagnostics_hide_invalid_input(tmp_path, monkeypatch, config):
    path = tmp_path / ".crewplane/config.yml"
    path.parent.mkdir()
    path.write_bytes(config)
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(app, ["memory", "search", "sample"])
    assert result.exit_code == 1
    assert "Memory error:" in result.output
    assert "private-marker" not in result.output
    assert "Traceback" not in result.output


@requires_project_memory
def test_search_inherits_each_limit_unless_overridden(tmp_path, monkeypatch):
    install_cli_fixture(monkeypatch)
    initialize_memory(
        tmp_path,
        LessonProposal(title="Parking A", body="Parking rules for visitors"),
        LessonProposal(title="Parking B", body="Parking rules for staff"),
    )
    config = tmp_path / ".crewplane/config.yml"
    config.write_bytes(b"settings: {memory: {max_records: 1, max_chars: 1}}\n")
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    for flags, expected in (
        ([], 0),
        (["--max-records", "2"], 0),
        (["--max-chars", "8000"], 1),
        (["--max-chars", "8000", "--max-records", "2"], 2),
    ):
        result = runner.invoke(app, ["memory", "search", "parking rules", *flags])
        assert result.exit_code == 0, result.output
        assert result.output.count("Parking rules for") == expected


@requires_project_memory
def test_search_honors_a_character_budget_above_the_default(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    memory = tmp_path / ".crewplane/memory"
    memory.mkdir(parents=True)
    (memory / "MEMORY.md").write_bytes(
        b"## LedgerBatch\n\n"
        + b"Retain every ledger entry. " * 320
        + b"End of ledger.\n"
    )
    runner = CliRunner()
    default = runner.invoke(app, ["memory", "search", "LedgerBatch"])
    assert default.exit_code == 0, default.output
    assert "End of ledger." not in default.output
    expanded = runner.invoke(
        app, ["memory", "search", "LedgerBatch", "--max-chars", "12000"]
    )
    assert expanded.exit_code == 0, expanded.output
    assert "End of ledger." in expanded.output


@requires_project_memory
@pytest.mark.parametrize("root_heading", [None, b"Project memory\n==============\n"])
def test_search_ignores_the_initialized_root_title_and_filename_for_admission(
    tmp_path, monkeypatch, root_heading
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path.parent / "empty-memory-assets"))
    runner = CliRunner()
    init = runner.invoke(app, ["memory", "init"])
    assert init.exit_code == 0, init.output
    path = tmp_path / ".crewplane/memory/MEMORY.md"
    path.write_bytes(
        (root_heading or path.read_bytes())
        + b"\n## Payment retry\n\nUse an idempotency key.\n"
    )

    unrelated = runner.invoke(
        app, ["memory", "search", "Reduce project memory consumption"]
    )
    relevant = runner.invoke(app, ["memory", "search", "Payment retry"])

    assert unrelated.exit_code == 0, unrelated.output
    assert "No memory context selected." in unrelated.output
    assert relevant.exit_code == 0, relevant.output
    assert "Use an idempotency key." in relevant.output

    path.write_bytes(path.read_bytes() + b"\nMonitor project memory consumption.\n")
    substantive = runner.invoke(
        app, ["memory", "search", "Reduce project memory consumption"]
    )
    assert substantive.exit_code == 0, substantive.output
    assert "Monitor project memory consumption." in substantive.output


@requires_project_memory
def test_search_abstains_for_generated_root_filename_across_case_only_rename(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "empty-memory-assets"))
    runner = CliRunner()
    init = runner.invoke(app, ["memory", "init"])
    assert init.exit_code == 0, init.output
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    observed = root.with_name("memory.md")
    if not observed.exists():
        pytest.skip("The test volume uses case-sensitive names.")
    root.write_bytes(
        root.read_bytes() + b"\n## Payment retry\n\nUse an idempotency key.\n"
    )
    before = runner.invoke(app, ["memory", "search", "Reduce MEMORY.md consumption"])
    assert before.exit_code == 0, before.output
    assert "No memory context selected." in before.output

    intermediate = root.rename(root.with_suffix(".tmp"))
    intermediate.rename(observed)
    after = runner.invoke(app, ["memory", "search", "Reduce MEMORY.md consumption"])
    relevant = runner.invoke(app, ["memory", "search", "Payment retry"])

    assert after.exit_code == 0, after.output
    assert "No memory context selected." in after.output
    assert relevant.exit_code == 0, relevant.output
    assert "Use an idempotency key." in relevant.output


@pytest.mark.parametrize(
    "removed",
    [
        "propose",
        "list",
        "show",
        "accept",
        "reject",
        "forget",
        "review",
        "extract",
        "import",
    ],
)
def test_obsolete_record_commands_are_unregistered(tmp_path, monkeypatch, removed):
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(app, ["memory", removed])
    assert result.exit_code == 2
    assert not (tmp_path / ".crewplane").exists()


@pytest.mark.parametrize("entry", ["symlink", "hardlink", "oversized"])
def test_search_rejects_unsafe_optional_config(tmp_path, monkeypatch, entry):
    initialize_memory(tmp_path)
    config = tmp_path / ".crewplane/config.yml"
    if entry == "oversized":
        config.write_bytes(b" " * (4 * 1024**2 + 1))
    else:
        target = tmp_path / "settings.yml"
        target.write_bytes(b"settings: {memory: {max_records: 1}}\n")
        if entry == "symlink":
            symlink_or_skip(config, target)
        else:
            config.hardlink_to(target)
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(app, ["memory", "search", "recall"])
    assert result.exit_code == 1 and "Memory error:" in result.output
    assert "No memory context selected" not in result.output

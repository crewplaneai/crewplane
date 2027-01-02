"""Shared policy defaults, overrides, and derived job budgets."""

import json
import re
from dataclasses import replace
from functools import partial
from pathlib import Path

import pytest

from scripts import run_tests, validation_policy
from tests.unit.packaging.ci_workflow_support import load_workflow


def policy_file(tmp_path: Path, setting: str, replacement: str) -> Path:
    source = (validation_policy.ROOT / "pyproject.toml").read_text(encoding="utf-8")
    source, count = re.subn(
        rf"^{setting} *=.*$", replacement, source, flags=re.MULTILINE
    )
    assert count == 1, setting
    path = tmp_path / "pyproject.toml"
    path.write_text(source, encoding="utf-8")
    return path


def test_job_budgets_combine_phases_before_rounding_up() -> None:
    policy = validation_policy.load_policy()
    platform = policy.platform("linux")
    policy = replace(
        policy,
        platforms={
            "linux": replace(platform, test_seconds=90, job_overhead_seconds=45),
            "darwin": replace(platform, test_seconds=50, job_overhead_seconds=10),
            "win32": replace(platform, test_seconds=50, job_overhead_seconds=11),
        },
        timeouts=replace(
            policy.timeouts,
            metadata_seconds=16,
            shutdown_seconds=10,
            reap_seconds=21,
            native_package_seconds=5,
            package_seconds=100,
            package_overhead_seconds=60,
            race_iteration_seconds=60,
            race_overhead_seconds=1,
        ),
        runner=replace(policy.runner, race_iterations=3),
        fuzz=replace(policy.fuzz, total_seconds=55, overhead_seconds=6),
    )
    assert policy.job_minutes() == {
        "linux": 3,
        "linux_test": 3,
        "uv_bootstrap": 2,
        "darwin": 1,
        "win32": 2,
        "package": 3,
        "testpypi": 5,
        "race": 2,
        "fuzz": 2,
    }


def test_linux_test_budget_allows_reaping_for_the_full_shutdown_timeout() -> None:
    policy = validation_policy.load_policy()
    linux = replace(policy.platform("linux"), test_seconds=90)
    timeouts = replace(policy.timeouts, shutdown_seconds=20, reap_seconds=10)
    policy = replace(
        policy, platforms={**policy.platforms, "linux": linux}, timeouts=timeouts
    )
    assert policy.job_minutes()["linux_test"] == 3


@pytest.mark.parametrize(
    "setting",
    ["metadata_seconds", "readiness_seconds", "scenario_seconds", "cleanup_seconds"],
)
@pytest.mark.parametrize("replacement", ["0", "-1", "true", '"10"', "nan", "inf"])
def test_invalid_timeout_fails_explicitly(
    tmp_path: Path, replacement: str, setting: str
) -> None:
    path = policy_file(tmp_path, setting, f"{setting} = {replacement}")
    with pytest.raises(ValueError, match=setting):
        validation_policy.load_policy(path)


@pytest.mark.parametrize(
    ("setting", "replacement"),
    [
        ("statement_floor", "statement_floor = 101"),
        ("statement_floor", "statement_flor = 96"),
        ("statement_floor", ""),
        ("race_iterations", "race_iterations = 0"),
        ("race_iterations", "race_iterations = 129"),
        ("default_profile", 'default_profile = "missing"'),
    ],
)
def test_invalid_policy_cannot_fall_back_to_script_defaults(
    tmp_path: Path, setting: str, replacement: str
) -> None:
    path = policy_file(tmp_path, setting, replacement)
    with pytest.raises(ValueError):
        validation_policy.load_policy(path)


def test_windows_package_checks_must_leave_room_for_setup(tmp_path: Path) -> None:
    overhead = validation_policy.load_policy().platform("win32").job_overhead_seconds
    path = policy_file(
        tmp_path, "native_package_seconds", f"native_package_seconds = {overhead}"
    )
    with pytest.raises(ValueError, match="Windows package checks"):
        validation_policy.load_policy(path)


def test_python_runner_reads_changed_floor_and_preserves_cli_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = policy_file(tmp_path, "statement_floor", "statement_floor = 97.5")
    monkeypatch.setattr(run_tests, "POLICY", validation_policy.load_policy(path))
    assert run_tests.parse_args([]).statement_floor == 97.5
    assert run_tests.parse_args(["--statement-floor", "95"]).statement_floor == 95


def test_export_uses_configured_race_iteration_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = policy_file(tmp_path, "race_iterations", "race_iterations = 2")
    monkeypatch.setattr(
        validation_policy, "load_policy", partial(validation_policy.load_policy, path)
    )
    assert validation_policy.main([]) == 0
    assert json.loads(capsys.readouterr().out)["race_iteration_ids"] == [1, 2]


def test_export_uses_checkout_policy_from_another_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text("invalid = [", encoding="utf-8")
    output = tmp_path / "github-output"
    assert validation_policy.main(["--github-output", str(output)]) == 0
    name, payload = output.read_text().strip().split("=", 1)
    assert name == "policy"
    exported = json.loads(payload)
    policy = validation_policy.load_policy()
    assert exported["job_minutes"] == policy.job_minutes()
    assert exported["race_iteration_ids"] == list(
        range(1, policy.runner.race_iterations + 1)
    )
    assert validation_policy.main(["--get", "runner.default_profile"]) == 0
    assert (
        capsys.readouterr().out.strip()
        == validation_policy.load_policy().runner.default_profile
    )


@pytest.mark.parametrize(
    ("workflow", "job", "budget"),
    [
        ("ci.yml", "uv-bootstrap", "uv_bootstrap"),
        ("ci.yml", "test", "linux"),
        ("ci.yml", "windows", "win32"),
        ("ci.yml", "macos", "darwin"),
        ("ci.yml", "package", "package"),
        ("nightly.yml", "shuffled-suite", "linux"),
        ("testpypi.yml", "build", "testpypi"),
        ("release.yml", "verify", "package"),
    ],
)
def test_ci_jobs_consume_the_shared_policy(
    workflow: str, job: str, budget: str
) -> None:
    jobs = load_workflow(workflow)["jobs"]
    assert jobs["policy"]["uses"] == "./.github/workflows/validation-policy.yml"
    needs = jobs[job]["needs"]
    assert "policy" in (needs if isinstance(needs, list) else [needs])
    assert (
        jobs[job]["timeout-minutes"]
        == "${{ fromJSON(needs.policy.outputs.policy).job_minutes." + budget + " }}"
    )

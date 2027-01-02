import os
import re
import subprocess
from pathlib import Path
from textwrap import dedent

import pytest
import yaml

from tests.helpers.isolated_git import GIT_COMMAND_TIMEOUT_SECONDS
from tests.helpers.processes import run_process
from tests.unit.packaging.ci_workflow_support import load_workflow, workflow_step_run
from tests.unit.packaging.release_surfaces_support import (
    ROOT,
    read_text,
    repo_path,
)

_PACKAGE_CHECKS = ("lint", "test", "windows", "macos", "race")


@pytest.mark.parametrize(
    "unsuccessful",
    [
        pytest.param({}, id="all-successful"),
        *(
            pytest.param({job: status}, id=f"{job}-{status}")
            for job in _PACKAGE_CHECKS
            for status in ("failure", "cancelled", "skipped")
        ),
        pytest.param({"macos": "failure", "race": "cancelled"}, id="multiple"),
    ],
)
def test_package_guard_requires_successful_checks(unsuccessful: dict[str, str]) -> None:
    package = load_workflow("ci.yml")["jobs"]["package"]
    assert set(package["needs"]) == {"policy", *_PACKAGE_CHECKS}
    assert package["if"] == "${{ always() }}"
    guard = package["steps"][0]["run"]
    for job in _PACKAGE_CHECKS:
        guard = guard.replace(
            "${{ needs." + job + ".result }}", unsuccessful.get(job, "success")
        )
    result = run_process(["bash", "-e", "-c", guard], check=False)
    assert (result.returncode == 0) is (not unsuccessful)


def test_ci_package_smoke_and_typechecks_precede_artifact_upload() -> None:
    steps = load_workflow("ci.yml")["jobs"]["package"]["steps"]
    acceptance = next(
        i
        for i, step in enumerate(steps)
        if "scripts/run_package_checks.py --profile ci" in step.get("run", "")
    )
    upload = next(
        i
        for i, step in enumerate(steps)
        if step.get("uses", "").startswith("actions/upload-artifact@")
    )
    assert acceptance < upload
    assert steps[upload]["with"]["path"] == "dist/*"
    assert steps[upload]["with"]["if-no-files-found"] == "error"
    assert all(step.get("run") != "uv build" for step in steps)


def test_ci_runs_full_suite_with_coverage_for_supported_python_versions() -> None:
    job = load_workflow("ci.yml")["jobs"]["test"]
    commands = [step.get("run", "") for step in job["steps"]]
    invocation = "uv run --locked --python ${{ matrix.python-version }} --extra dev"
    assert (
        "uv sync --locked --python ${{ matrix.python-version }} --extra dev --extra stress"
        in commands
    )
    assert (
        f"{invocation} --extra stress python scripts/run_tests.py --profile "
        + "${{ matrix.python-version == '3.13' && 'pr-313' || 'pr-314' }} --suite all"
        in commands
    )
    assert f"{invocation} crewplane --help" in commands
    (test_step,) = [step for step in job["steps"] if step.get("name") == "Run tests"]
    assert (
        test_step["timeout-minutes"]
        == "${{ fromJSON(needs.policy.outputs.policy).job_minutes.linux_test }}"
    )


@pytest.mark.parametrize(
    ("job_id", "runner"),
    [
        ("test", "ubuntu-latest"),
        ("macos", "macos-latest"),
        ("windows", "windows-latest"),
    ],
)
def test_ci_runs_platform_suites_in_parallel(job_id: str, runner: str) -> None:
    job = load_workflow("ci.yml")["jobs"][job_id]
    assert job["runs-on"] == runner
    assert set(job["needs"]) == {"policy", "uv-bootstrap"}
    assert job["strategy"]["matrix"] == {"python-version": ["3.13", "3.14"]}
    assert job["strategy"]["fail-fast"] == "false"
    assert "max-parallel" not in job["strategy"]
    assert not job.get("continue-on-error")


def test_ci_runs_full_macos_suite_and_cli_smoke() -> None:
    job = load_workflow("ci.yml")["jobs"]["macos"]
    commands = [step.get("run", "") for step in job["steps"]]
    prefix = "uv run --locked --python ${{ matrix.python-version }} --extra dev"
    assert (
        "uv sync --locked --python ${{ matrix.python-version }} --extra dev" in commands
    )
    assert (
        f"{prefix} python scripts/run_tests.py --profile nightly --suite all"
        in commands
    )
    assert f"{prefix} crewplane --help" in commands


def test_nightly_only_runs_shuffled_and_race_tests() -> None:
    nightly = load_workflow("nightly.yml")
    assert "workflow_dispatch" in nightly["on"]
    assert nightly["on"]["schedule"]
    assert set(nightly["jobs"]) == {"policy", "shuffled-suite", "race"}
    shuffled = nightly["jobs"]["shuffled-suite"]
    assert shuffled["runs-on"] == "ubuntu-latest"
    assert shuffled["needs"] == "policy"
    assert shuffled["env"]["CREWPLANE_RANDOM_SEED"] == "${{ github.run_id }}"
    assert "uv sync --locked --python 3.13 --extra dev --extra stress" in [
        step.get("run", "") for step in shuffled["steps"]
    ]


def test_ci_and_nightly_share_the_parallel_race_matrix() -> None:
    ci = load_workflow("ci.yml")["jobs"]["race"]
    nightly = load_workflow("nightly.yml")["jobs"]["race"]
    assert set(ci["needs"]) == {"policy", "uv-bootstrap"}
    assert nightly["needs"] == "policy"
    assert ci["uses"] == nightly["uses"] == "./.github/workflows/race-tests.yml"
    assert (
        ci["with"]
        == nightly["with"]
        == {"policy": "${{ needs.policy.outputs.policy }}"}
    )

    race = load_workflow("race-tests.yml")["jobs"]["race"]
    assert race["runs-on"] == "${{ matrix.os }}"
    assert race["strategy"]["matrix"] == {
        "os": ["ubuntu-latest", "windows-latest"],
        "iteration": "${{ fromJSON(inputs.policy).race_iteration_ids }}",
    }
    assert race["strategy"]["fail-fast"] == "false"
    assert "max-parallel" not in race["strategy"]
    assert race["timeout-minutes"] == "${{ fromJSON(inputs.policy).job_minutes.race }}"
    assert "uv sync --locked --python 3.13 --extra dev" in [
        step.get("run", "") for step in race["steps"]
    ]


@pytest.mark.parametrize(
    ("workflow", "job_id", "profile"),
    [
        ("nightly.yml", "shuffled-suite", "nightly-shuffle"),
        ("race-tests.yml", "race", "race"),
    ],
)
@pytest.mark.parametrize("exit_code", [0, 7])
def test_stress_jobs_run_once_and_propagate_failures(
    tmp_path: Path, workflow: str, job_id: str, profile: str, exit_code: int
) -> None:
    job = load_workflow(workflow)["jobs"][job_id]
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    log = tmp_path / "invocations"
    fake_uv = fake_bin / "uv"
    fake_uv.write_text(
        dedent("""\
            #!/bin/sh
            printf '%s\\0' "$@" >> "$FAKE_UV_LOG"
            printf '\\n' >> "$FAKE_UV_LOG"
            exit "$FAKE_UV_STATUS"
            """),
        encoding="utf-8",
        newline="\n",
    )
    fake_uv.chmod(0o755)
    result = run_process(
        [
            "bash",
            "-e",
            "-c",
            next(
                step["run"]
                for step in job["steps"]
                if step.get("name", "").startswith("Run ")
            ),
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            **job["env"],
            "CREWPLANE_RANDOM_SEED": "123",
            "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
            "FAKE_UV_LOG": str(log),
            "FAKE_UV_STATUS": str(exit_code),
        },
    )
    assert result.returncode == exit_code, result.stderr
    invocations = [
        line.rstrip("\0").split("\0") for line in log.read_text().splitlines()
    ]
    (invocation,) = invocations
    assert invocation[invocation.index("python") :] == [
        "python",
        "scripts/run_tests.py",
        "--profile",
        profile,
    ]


def test_weekly_uv_update_preserves_trusted_code_and_limits_write_scope() -> None:
    workflow = load_workflow("ci-tooling-update.yml")
    assert "workflow_dispatch" in workflow["on"]
    assert workflow["on"]["schedule"] == [{"cron": "30 20 * * 1"}]
    assert "ci-tooling-update" not in load_workflow("nightly.yml")["jobs"]
    job = workflow["jobs"]["uv-bootstrap-update"]
    assert job["permissions"] == {
        "actions": "write",
        "contents": "write",
        "pull-requests": "read",
    }
    steps = job["steps"]
    preserve = next(
        i
        for i, step in enumerate(steps)
        if "cp scripts/update_uv_bootstrap.py" in step.get("run", "")
    )
    select = next(i for i, step in enumerate(steps) if step.get("id") == "lane")
    assert preserve < select
    assert '"$RUNNER_TEMP/scripts/update_uv_bootstrap.py"' in steps[preserve]["run"]
    selection = workflow_step_run(job, "lane")
    assert "isCrossRepository == false" in selection
    assert "--app dependabot" in selection
    checkout = next(
        i for i, step in enumerate(steps) if "git checkout" in step.get("run", "")
    )
    install = next(
        i for i, step in enumerate(steps) if "uv sync" in step.get("run", "")
    )
    assert select < install < checkout
    assert "uv sync --locked --no-build --no-install-local" in steps[install]["run"]
    formula = next(step for step in steps if step.get("id") == "homebrew")
    assert (
        formula["if"] == steps[install]["if"] == "steps.lane.outputs.uv_lock == 'true'"
    )
    update = next(
        step
        for step in steps
        if 'scripts/update_uv_bootstrap.py update "$version"' in step.get("run", "")
    )
    publish = next(step for step in steps if step.get("id") == "publish")
    assert update["if"] == "steps.lane.outputs.uv_pin == 'true'"
    assert (
        publish["if"] == steps[checkout]["if"] == "steps.lane.outputs.active == 'true'"
    )
    assert 'cd "$RUNNER_TEMP"' in update["run"]
    assert "BASH_REMATCH[1]" in update["run"]
    assert ".github/workflows" not in update["run"]
    commands = "\n".join(step.get("run", "") for step in steps)
    assert "gh workflow run ci.yml" in commands
    for forbidden in (
        "gh pr create",
        "gh pr edit",
        "update latest",
        "automation/ci-tooling",
        "automation_pr",
    ):
        assert forbidden not in commands


def test_github_workflow_actions_are_immutably_pinned() -> None:
    workflows = sorted(repo_path(".github", "workflows").glob("*.yml"))
    for workflow in workflows:
        for line_number, line in enumerate(
            workflow.read_text(encoding="utf-8").splitlines(), start=1
        ):
            if "uses:" not in line:
                continue
            action = line.split("uses:", 1)[1].split("#", 1)[0].strip()
            if action.startswith("./"):
                # Local reusable workflows use the caller\'s commit.
                assert re.fullmatch(r"\./\.github/workflows/[\w-]+\.ya?ml", action)
                assert (ROOT / action).is_file()
                continue
            pin_pattern = (
                r"docker://[^@\s]+@sha256:[0-9a-f]{64}"
                if action.startswith("docker://")
                else r"[^@\s]+@[0-9a-f]{40}"
            )
            assert re.fullmatch(pin_pattern, action), (
                f"{workflow.relative_to(ROOT)}:{line_number} is not immutably pinned"
            )


def test_weekly_uv_update_job_propagates_pull_request_query_failures(
    tmp_path: Path,
) -> None:
    workflow = yaml.safe_load(
        read_text(".github", "workflows", "ci-tooling-update.yml")
    )
    update_job = workflow["jobs"]["uv-bootstrap-update"]
    lane_commands = workflow_step_run(update_job, "lane")
    repository = tmp_path / "repository"
    repository.mkdir()
    subprocess.run(
        ["git", "init", "-q"],
        cwd=repository,
        check=True,
        timeout=GIT_COMMAND_TIMEOUT_SECONDS,
    )
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_gh = fake_bin / "gh"
    fake_gh.write_text("#!/bin/sh\nexit 42\n", encoding="utf-8", newline="\n")
    fake_gh.chmod(0o755)
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    github_output = tmp_path / "github-output"
    env = os.environ.copy()
    env.update(
        {
            "GITHUB_OUTPUT": str(github_output),
            "PATH": f"{fake_bin}{os.pathsep}{env['PATH']}",
            "RUNNER_TEMP": str(runner_temp),
        }
    )

    failed_selection = run_process(
        ["bash", "-c", lane_commands], cwd=repository, env=env, check=False
    )

    assert failed_selection.returncode == 42
    assert not github_output.exists()


def test_security_scanning_write_permissions_are_job_scoped() -> None:
    for workflow_name, job_name in (
        ("scorecard.yml", "scorecard"),
        ("codeql.yml", "analyze"),
    ):
        workflow = yaml.safe_load(read_text(".github", "workflows", workflow_name))

        assert workflow["permissions"] == {"contents": "read"}
        assert workflow["jobs"][job_name]["permissions"] == {
            "contents": "read",
            "security-events": "write",
        }


def test_scorecard_image_produces_the_sarif_report_for_upload() -> None:
    steps = load_workflow("scorecard.yml")["jobs"]["scorecard"]["steps"]
    analysis, upload = steps

    assert analysis["uses"].startswith("docker://ghcr.io/ossf/scorecard-action@sha256:")
    assert analysis["env"] == {
        "INPUT_REPO_TOKEN": "${{ github.token }}",
        "INPUT_FILE_MODE": "archive",
        "INPUT_RESULTS_FILE": upload["with"]["sarif_file"],
        "INPUT_RESULTS_FORMAT": "sarif",
        "INPUT_PUBLISH_RESULTS": "false",
    }
    assert upload["uses"].startswith("github/codeql-action/upload-sarif@")


def test_testpypi_workflow_uses_trusted_publishing() -> None:
    testpypi = yaml.safe_load(read_text(".github", "workflows", "testpypi.yml"))
    publisher = testpypi["jobs"]["publish-testpypi"]
    assert publisher["environment"]["name"] == "testpypi"
    assert publisher["permissions"] == {"id-token": "write", "contents": "read"}
    assert "skip-existing" not in "\n".join(
        step.get("run", "") + str(step.get("with", {})) for step in publisher["steps"]
    )


def test_windows_required_jobs_execute_suite_and_both_installed_wheels() -> None:
    job = load_workflow("ci.yml")["jobs"]["windows"]
    commands = [step.get("run", "") for step in job["steps"]]
    prefix = "uv run --locked --python ${{ matrix.python-version }} --extra dev"
    assert (
        commands.index(f"{prefix} python scripts/run_tests.py --profile windows")
        < commands.index(f"{prefix} crewplane --help")
        < commands.index(
            f"{prefix} python scripts/run_package_checks.py --profile windows"
        )
    )
    assert not job.get("continue-on-error")
    assert all("make " not in command for command in commands)


@pytest.mark.parametrize(
    ("workflow_name", "job_name"),
    [
        ("ci.yml", "test"),
        ("ci.yml", "windows"),
        ("ci.yml", "package"),
        ("testpypi.yml", "build"),
        ("ci.yml", "macos"),
        ("nightly.yml", "shuffled-suite"),
        ("race-tests.yml", "race"),
    ],
)
def test_all_test_lanes_upload_available_diagnostics_on_failure(
    workflow_name, job_name
) -> None:
    steps = load_workflow(workflow_name)["jobs"][job_name]["steps"]
    (upload,) = [
        step for step in steps if step.get("with", {}).get("path") == "test-results/"
    ]
    if job_name == "race":
        assert upload["with"]["name"] == "race-${{ runner.os }}-${{ matrix.iteration }}"
    if job_name in {"test", "macos", "windows"}:
        assert "${{ matrix.python-version }}" in upload["with"]["name"]
    assert upload["if"] == "${{ always() }}"
    assert upload["with"]["if-no-files-found"] == "ignore"
    assert upload["with"]["include-hidden-files"] == "true"
    assert upload["uses"].startswith("actions/upload-artifact@")
    assert all("python -m pytest" not in step.get("run", "") for step in steps)


def test_testpypi_checks_full_suite_and_installed_artifact_before_upload() -> None:
    workflow = load_workflow("testpypi.yml")
    steps = workflow["jobs"]["build"]["steps"]
    commands = [step.get("run", "") for step in steps]
    suite = next(
        i
        for i, command in enumerate(commands)
        if "scripts/run_tests.py --profile testpypi" in command
    )
    acceptance = next(
        i
        for i, command in enumerate(commands)
        if "scripts/run_package_checks.py --profile testpypi" in command
    )
    upload = next(
        i
        for i, step in enumerate(steps)
        if step.get("with", {}).get("path") == "dist/*"
    )
    assert suite < acceptance < upload
    assert workflow["jobs"]["publish-testpypi"]["needs"] == "build"

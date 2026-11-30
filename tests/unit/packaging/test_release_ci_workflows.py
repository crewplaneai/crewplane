import os
import re
import subprocess
from pathlib import Path
from textwrap import dedent

import pytest
import yaml

from scripts.validation_policy import load_policy
from tests.helpers.isolated_git import GIT_COMMAND_TIMEOUT_SECONDS
from tests.helpers.processes import run_process
from tests.unit.packaging.ci_workflow_support import load_workflow, workflow_step_run
from tests.unit.packaging.release_surfaces_support import (
    ROOT,
    read_text,
    repo_path,
)


@pytest.mark.parametrize(
    "windows_status", ["success", "failure", "cancelled", "skipped"]
)
@pytest.mark.parametrize("lint_status", ["success", "failure", "cancelled", "skipped"])
@pytest.mark.parametrize("test_status", ["success", "failure", "cancelled", "skipped"])
def test_package_guard_requires_successful_checks(
    lint_status: str, test_status: str, windows_status: str
) -> None:
    workflow = yaml.load(
        read_text(".github", "workflows", "ci.yml"), Loader=yaml.BaseLoader
    )
    package = workflow["jobs"]["package"]
    assert {"lint", "test", "windows"} <= set(package["needs"])
    assert package["if"] == "${{ always() }}"
    guard = package["steps"][0]["run"]
    guard = (
        guard.replace("${{ needs.lint.result }}", lint_status)
        .replace("${{ needs.test.result }}", test_status)
        .replace("${{ needs.windows.result }}", windows_status)
    )
    result = run_process(["bash", "-e", "-c", guard], check=False)
    assert (result.returncode == 0) is (
        lint_status == test_status == windows_status == "success"
    )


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
    assert {"3.13", "3.14"} <= set(job["strategy"]["matrix"]["python-version"])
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


def test_nightly_covers_supported_platforms_and_python_versions() -> None:
    nightly = load_workflow("nightly.yml")
    job = nightly["jobs"]["cross-platform"]
    matrix = job["strategy"]["matrix"]
    assert set(matrix["os"]) == {"ubuntu-latest", "macos-latest", "windows-latest"}
    assert {"3.13", "3.14"} <= set(matrix["python-version"])
    commands = [step.get("run", "") for step in job["steps"]]
    assert (
        "uv sync --locked --python ${{ matrix.python-version }} --extra dev" in commands
    )
    assert (
        "uv run --locked --python ${{ matrix.python-version }} --extra dev python scripts/run_tests.py --profile nightly --suite ${{ runner.os == 'Windows' && 'core' || 'all' }}"
        in commands
    )
    shuffled = nightly["jobs"]["shuffled-suite"]
    assert shuffled["env"]["CREWPLANE_RANDOM_SEED"] == "${{ github.run_id }}"
    assert "uv sync --locked --python 3.13 --extra dev --extra stress" in [
        step.get("run", "") for step in shuffled["steps"]
    ]
    focused = nightly["jobs"]["focused-race-loop"]
    assert (
        focused["env"]["FOCUSED_RACE_ITERATIONS"]
        == "${{ fromJSON(needs.policy.outputs.policy).runner.race_iterations }}"
    )
    assert shuffled["runs-on"] == "ubuntu-latest"
    assert focused["runs-on"] == "${{ matrix.os }}"
    assert set(focused["strategy"]["matrix"]["os"]) == {
        "ubuntu-latest",
        "windows-latest",
    }
    assert focused["strategy"]["fail-fast"] == "false"
    upload = next(
        step
        for step in focused["steps"]
        if step.get("name") == "Upload test diagnostics"
    )
    assert upload["with"]["name"] == "nightly-race-${{ runner.os }}"


@pytest.mark.parametrize("job_id", ["shuffled-suite", "focused-race-loop"])
@pytest.mark.parametrize("exit_code", [0, 7])
def test_nightly_canaries_run_configured_tests_and_propagate_failures(
    tmp_path: Path, job_id: str, exit_code: int
) -> None:
    job = load_workflow("nightly.yml")["jobs"][job_id]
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
            "FOCUSED_RACE_ITERATIONS": str(load_policy().runner.race_iterations),
            "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
            "FAKE_UV_LOG": str(log),
            "FAKE_UV_STATUS": str(exit_code),
        },
    )
    assert result.returncode == exit_code, result.stderr
    invocations = [
        line.rstrip("\0").split("\0") for line in log.read_text().splitlines()
    ]
    if job_id == "shuffled-suite":
        expected = ["python", "scripts/run_tests.py", "--profile", "nightly-shuffle"]
        assert len(invocations) == 1
    else:
        expected = ["python", "scripts/run_tests.py", "--profile", "race"]
        assert len(invocations) == (
            load_policy().runner.race_iterations if exit_code == 0 else 1
        )
    for invocation in invocations:
        assert invocation[invocation.index("python") :] == expected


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
    assert 'any(.files[]; .path == "packaging/uv-bootstrap-version.txt")' in selection
    update = next(
        step
        for step in steps
        if 'scripts/update_uv_bootstrap.py update "$version"' in step.get("run", "")
    )
    publish = next(step for step in steps if step.get("id") == "publish")
    assert update["if"] == publish["if"] == "steps.lane.outputs.active == 'true'"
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
    assert job["runs-on"] == "windows-latest"
    assert set(job["strategy"]["matrix"]["python-version"]) == {"3.13", "3.14"}
    commands = [step.get("run", "") for step in job["steps"]]
    prefix = "uv run --locked --python ${{ matrix.python-version }} --extra dev"
    assert f"{prefix} python scripts/run_tests.py --profile windows" in commands
    assert (
        f"{prefix} python scripts/run_package_checks.py --profile windows" in commands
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
        ("nightly.yml", "cross-platform"),
        ("nightly.yml", "shuffled-suite"),
        ("nightly.yml", "focused-race-loop"),
    ],
)
def test_all_test_lanes_upload_available_diagnostics_on_failure(
    workflow_name, job_name
) -> None:
    steps = load_workflow(workflow_name)["jobs"][job_name]["steps"]
    (upload,) = [
        step for step in steps if step.get("with", {}).get("path") == "test-results/"
    ]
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

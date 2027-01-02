import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts.release import state
from tests.helpers import isolated_git as git_support
from tests.helpers.platforms import requires_posix
from tests.helpers.processes import run_process
from tests.unit.packaging.ci_workflow_support import load_workflow, workflow_step_run
from tests.unit.packaging.release_surfaces_support import (
    ROOT,
    read_text,
    write_executable,
)
from tests.unit.packaging.release_tool_support import release_state_fixture

isolated_git = git_support.isolated_git


def test_ci_checks_uv_bootstrap_metadata_before_installing_dependencies() -> None:
    jobs = load_workflow("ci.yml")["jobs"]
    steps = jobs["uv-bootstrap"]["steps"]
    bootstrap = next(
        i
        for i, step in enumerate(steps)
        if step.get("run") == "python scripts/update_uv_bootstrap.py check"
    )
    install = next(
        i for i, step in enumerate(steps) if "setup-uv@" in step.get("uses", "")
    )
    formula = next(
        i
        for i, step in enumerate(steps)
        if "scripts/release.py homebrew-resources --check" in step.get("run", "")
    )
    assert bootstrap < install < formula
    for job in ("lint", "test", "windows", "macos", "race"):
        needs = jobs[job]["needs"]
        assert "uv-bootstrap" in (needs if isinstance(needs, list) else [needs])


def test_uv_update_follows_pull_request_ci_without_requiring_success() -> None:
    workflow = yaml.load(
        read_text(".github", "workflows", "ci-tooling-update.yml"),
        Loader=yaml.BaseLoader,
    )
    assert workflow["on"]["workflow_run"] == {
        "workflows": ["ci"],
        "types": ["completed"],
        "branches": ["dependabot/**"],
    }
    assert "schedule" in workflow["on"]
    assert "workflow_dispatch" in workflow["on"]
    assert workflow["concurrency"]["cancel-in-progress"] == "false"
    assert workflow["concurrency"]["queue"] == "max"
    job = workflow["jobs"]["uv-bootstrap-update"]
    for condition in (
        "github.repository == 'crewplaneai/crewplane'",
        "github.ref == 'refs/heads/master'",
        "github.event_name != 'workflow_run'",
        "github.event.workflow_run.event == 'pull_request'",
        "github.event.workflow_run.head_repository.full_name == github.repository",
    ):
        assert condition in job["if"]
    assert "conclusion" not in job["if"]
    assert job["steps"][0]["with"]["ref"] == "master"
    selection = next(step for step in job["steps"] if step.get("id") == "lane")
    assert selection["env"]["TARGET_HEAD_REF"] == (
        "${{ github.event.workflow_run.head_branch }}"
    )
    dispatch = next(
        step for step in job["steps"] if "gh workflow run ci.yml" in step.get("run", "")
    )
    assert dispatch["if"] == "steps.publish.outputs.published == 'true'"


def run_uv_selection(
    tmp_path: Path, target_head: str, candidates: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    job = load_workflow("ci-tooling-update.yml")["jobs"]["uv-bootstrap-update"]
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    with (tmp_path / "prs").open("w", encoding="utf-8", newline="\n") as prs:
        for number, (branch, files) in enumerate(candidates.items(), start=56):
            prs.write(f"{number}\t{branch}\n")
            (tmp_path / f"files-{number}").write_text(
                files, encoding="utf-8", newline="\n"
            )
    write_executable(
        fake_bin / "gh",
        '#!/bin/sh\ncase "$2" in\n'
        "list) cat prs ;;\n"
        'view) cat "files-$3" ;;\n'
        "*) exit 99 ;;\nesac\n",
    )
    write_executable(
        fake_bin / "git",
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$GIT_LOG"\n',
    )
    return run_process(
        ["bash", "-c", workflow_step_run(job, "lane")],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_OUTPUT": str(tmp_path / "output"),
            "TARGET_HEAD_REF": target_head,
            "GIT_LOG": str(tmp_path / "git-log"),
        },
        check=False,
        timeout=10,
    )


_UPDATE = "dependabot/uv/update"
_OTHER = "dependabot/uv/other"
_PIN = "packaging/uv-bootstrap-version.txt"


@pytest.mark.parametrize(
    ("target_head", "candidates", "expected_head"),
    [
        (_UPDATE, {_UPDATE: _PIN}, _UPDATE),
        (_UPDATE, {_UPDATE: "uv.lock", _OTHER: _PIN}, _UPDATE),
        (_UPDATE, {_UPDATE: f"uv.lock\n{_PIN}"}, _UPDATE),
        (_UPDATE, {_UPDATE: "other/uv.lock"}, ""),
        ("dependabot/github-actions/update", {_UPDATE: "uv.lock"}, ""),
        ("", {_UPDATE: _PIN}, _UPDATE),
        ("", {_UPDATE: "pyproject.toml\nuv.lock"}, _UPDATE),
        ("", {_UPDATE: "pyproject.toml"}, ""),
        ("", {_UPDATE: _PIN, _OTHER: "uv.lock"}, _UPDATE),
        ("", {_OTHER: "uv.lock", _UPDATE: f"uv.lock\n{_PIN}"}, _UPDATE),
        ("", {_OTHER: "uv.lock", _UPDATE: _PIN}, _UPDATE),
        ("", {}, ""),
    ],
)
@requires_posix
def test_uv_update_selects_matching_branch(
    tmp_path: Path, target_head: str, candidates: dict[str, str], expected_head: str
) -> None:
    result = run_uv_selection(tmp_path, target_head, candidates)

    assert result.returncode == 0, result.stderr
    output = (tmp_path / "output").read_text().splitlines()
    git_log = (tmp_path / "git-log").read_text()
    if not expected_head:
        assert output == ["active=false"]
        assert "fetch" not in git_log
        return

    outputs = dict(line.split("=", 1) for line in output)
    assert outputs["active"] == "true"
    assert outputs["head_ref"] == expected_head
    files = candidates[expected_head].splitlines()
    assert (outputs.get("uv_lock") == "true") == ("uv.lock" in files)
    assert (outputs.get("uv_pin") == "true") == (_PIN in files)
    assert f"fetch --no-tags origin master {expected_head}" in git_log


@pytest.mark.parametrize("files", ["uv.lock", _PIN])
@requires_posix
def test_uv_update_rejects_ambiguous_selection(tmp_path: Path, files: str) -> None:
    result = run_uv_selection(tmp_path, "", {_UPDATE: files, _OTHER: files})

    assert result.returncode == 1
    assert "found 2" in result.stderr
    assert "fetch" not in (tmp_path / "git-log").read_text()


@requires_posix
def test_lock_update_publishes_only_the_formula_once(
    tmp_path: Path, isolated_git: git_support.IsolatedGit
) -> None:
    job = load_workflow("ci-tooling-update.yml")["jobs"]["uv-bootstrap-update"]
    branch = "dependabot/uv/update"
    runner = tmp_path / "runner"
    output = tmp_path / "output"
    env = {
        **isolated_git.environment,
        "RUNNER_TEMP": str(runner),
        "HEAD_REF": branch,
        "GITHUB_OUTPUT": str(output),
    }
    run_process(
        ["bash", "-c", workflow_step_run(job, "preserve")],
        cwd=ROOT,
        env=env,
        check=True,
    )
    (runner / "release-env").symlink_to(sys.prefix, target_is_directory=True)

    repo = tmp_path / "checkout"
    context, _, formula, _ = release_state_fixture(repo)
    state.sync_homebrew_formula_metadata(context, formula.sha256)
    lock = repo / "uv.lock"
    lock.write_bytes(lock.read_bytes().replace(b"typer-0.0.0", b"typer-1.0.0"))
    origin = tmp_path / "origin.git"
    isolated_git.run(tmp_path, "init", "--bare", str(origin))
    isolated_git.run(repo, "init", "--initial-branch", branch)
    isolated_git.run(repo, "remote", "add", "origin", str(origin))
    isolated_git.run(repo, "add", ".")
    isolated_git.run(repo, "commit", "-m", "Update uv.lock")
    isolated_git.run(repo, "push", "origin", branch)
    (repo / "README.md").write_bytes(b"unrelated change\n")

    def sync_and_publish() -> str:
        for step in ("homebrew", "publish"):
            command = ["bash", "-c", workflow_step_run(job, step)]
            run_process(command, cwd=repo, env=env, check=True)
        return output.read_text().splitlines()[-1]

    assert sync_and_publish() == "published=true"
    published_head = isolated_git.run_text(origin, "rev-parse", branch)
    changed = isolated_git.run_text(origin, "diff", "--name-only", f"{branch}^", branch)
    assert changed == formula.path.relative_to(repo).as_posix()
    assert state.verify_homebrew_formula(context, manifest=None) == []
    assert sync_and_publish() == "published=false"

    isolated_git.run(repo, "switch", "-c", "master", f"{branch}^")
    isolated_git.run(repo, "commit", "-am", "Update README on master")
    isolated_git.run(repo, "switch", branch)
    isolated_git.run(repo, "rebase", "master")
    assert sync_and_publish() == "published=false"
    assert isolated_git.run_text(origin, "rev-parse", branch) == published_head

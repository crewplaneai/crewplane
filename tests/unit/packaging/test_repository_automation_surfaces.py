import json
import re
import shutil
import subprocess
import tomllib

import pytest
import yaml

from tests.helpers.isolated_git import IsolatedGit
from tests.helpers.processes import PROCESS_TIMEOUT_SECONDS
from tests.unit.packaging.ci_workflow_support import load_workflow
from tests.unit.packaging.release_surfaces_support import (
    load_pyproject,
    read_text,
    repo_path,
)


def test_large_file_hook_enforces_repository_size_limit() -> None:
    config = yaml.safe_load(read_text(".pre-commit-config.yaml"))
    hooks = [
        hook
        for repository in config["repos"]
        for hook in repository["hooks"]
        if hook["id"] == "check-added-large-files"
    ]
    assert len(hooks) == 1
    assert set(hooks[0]["args"]) == {"--maxkb=1024", "--enforce-all"}
    workflow = yaml.safe_load(read_text(".github", "workflows", "ci.yml"))
    commands = "\n".join(
        step.get("run", "") for step in workflow["jobs"]["lint"]["steps"]
    )
    assert re.search(
        r"uvx pre-commit==[0-9]+\.[0-9]+\.[0-9]+ run --all-files", commands
    )


def test_fixture_shebangs_require_executable_mode(isolated_git: IsolatedGit) -> None:
    if not repo_path(".git").exists():
        pytest.skip("Checking executable modes requires a Git checkout")

    entries = isolated_git.run_text(
        repo_path(), "ls-files", "--stage", "-z", ":(glob)tests/**/fixtures/**/*.py"
    )
    for entry in entries.split("\0"):
        if not entry:
            continue
        metadata, path = entry.split("\t", 1)
        if repo_path(path).read_bytes().startswith(b"#!"):
            assert metadata.startswith("100755 "), f"git add --chmod=+x -- {path}"


def test_ruff_lint_rejects_debugger_calls() -> None:
    ruff_lint = load_pyproject()["tool"]["ruff"]["lint"]
    assert "T10" in ruff_lint["select"]


def test_pre_commit_hooks_are_immutable_and_dependabot_managed() -> None:
    pre_commit_text = read_text(".pre-commit-config.yaml")
    pre_commit = yaml.safe_load(pre_commit_text)
    hook_repository = next(
        repository
        for repository in pre_commit["repos"]
        if repository["repo"] == "https://github.com/pre-commit/pre-commit-hooks"
    )

    hook_revision = hook_repository["rev"]
    assert isinstance(hook_revision, str)
    assert re.fullmatch(r"[0-9a-f]{40}", hook_revision)
    dependabot = yaml.safe_load(read_text(".github", "dependabot.yml"))
    pre_commit_updates = [
        update
        for update in dependabot["updates"]
        if update["package-ecosystem"] == "pre-commit"
    ]
    assert len(pre_commit_updates) == 1
    assert pre_commit_updates[0]["directory"] == "/"
    assert {"dependencies", "status: needs-triage", "area: ci"} <= set(
        pre_commit_updates[0]["labels"]
    )


def test_label_automation_uses_declared_labels() -> None:
    labels = json.loads(read_text(".github", "labels.json"))
    label_names = [label["name"] for label in labels]
    assert len(label_names) == len(set(label_names))
    declared_labels = set(label_names)

    template_labels: set[str] = set()
    template_paths = [
        *repo_path(".github", "ISSUE_TEMPLATE").glob("*.yml"),
        *repo_path(".github", "DISCUSSION_TEMPLATE").glob("*.yml"),
    ]
    for template_path in template_paths:
        template = yaml.safe_load(template_path.read_text(encoding="utf-8"))
        template_labels.update(template.get("labels", []))

    path_labels = yaml.safe_load(read_text(".github", "labeler.yml"))
    referenced_labels = {
        "status: needs-triage",
        "dependencies",
        *template_labels,
        *path_labels,
    }
    assert referenced_labels <= declared_labels
    packaging_globs = path_labels["area: packaging"][0]["changed-files"][0][
        "any-glob-to-any-file"
    ]
    assert "packaging/**" in packaging_globs
    assert load_workflow("issue-triage.yml")["on"] == {
        "issues": {"types": ["opened", "reopened"]}
    }

    dependabot = yaml.safe_load(read_text(".github", "dependabot.yml"))
    for update in dependabot["updates"]:
        assert {"dependencies", "status: needs-triage"} <= set(update["labels"])

    sync = read_text(".github", "workflows", "sync-labels.yml")
    assert 'branches: ["master"]' in sync
    assert "inputs.prune || 'false'" in sync


def test_pr_labeling_runs_only_for_same_repository_pull_requests() -> None:
    labeler = load_workflow("pr-labeler.yml")
    assert labeler["on"] == {
        "pull_request": {
            "types": ["opened", "synchronize", "reopened", "ready_for_review"]
        }
    }
    assert labeler["permissions"]["pull-requests"] == "write"
    job = labeler["jobs"]["label"]
    assert (
        "github.event.pull_request.head.repo.full_name == github.repository"
        in job["if"]
    )
    assert "github.event.pull_request.user.login != 'dependabot[bot]'" in job["if"]
    labels = next(
        step
        for step in job["steps"]
        if step.get("uses", "").startswith("actions/labeler@")
    )
    assert labels["with"]["sync-labels"] == "true"


def test_pr_triage_labels_the_opened_or_reopened_pull_request() -> None:
    steps = load_workflow("pr-labeler.yml")["jobs"]["label"]["steps"]
    triage = next(
        step
        for step in steps
        if step.get("uses", "").startswith("actions/github-script@")
    )
    assert triage["if"] == (
        "github.event.action == 'opened' || github.event.action == 'reopened'"
    )
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to execute the PR triage script")

    harness = repo_path("tests", "fixtures", "packaging", "assert_pr_triage.mjs")
    subprocess.run(
        [node, harness, triage["with"]["script"]],
        check=True,
        timeout=PROCESS_TIMEOUT_SECONDS,
    )


def test_manual_label_sync_fails_outside_master() -> None:
    workflow = yaml.safe_load(read_text(".github", "workflows", "sync-labels.yml"))
    steps = workflow["jobs"]["sync-labels"]["steps"]
    guard = steps[0]

    assert guard["if"] == "github.ref != 'refs/heads/master'"
    assert "exit 1" in guard["run"]
    assert steps[1]["uses"].startswith("actions/checkout@")


def test_repository_gitattributes_preserve_blob_exact_workspace_compatibility() -> None:
    attributes = read_text(".gitattributes")
    policy_lines = {
        line.strip()
        for line in attributes.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }

    assert "* -text" in policy_lines
    assert "text=" not in attributes
    assert " eol=" not in attributes
    assert " crlf=" not in attributes
    assert "working-tree-encoding" not in attributes


def test_dependency_review_covers_python_and_npm_manifests() -> None:
    workflow = yaml.load(
        read_text(".github", "workflows", "dependency-review.yml"),
        Loader=yaml.BaseLoader,
    )
    paths = set(workflow["on"]["pull_request"]["paths"])

    assert {"pyproject.toml", "uv.lock", "packaging/npm/package*.json"} <= paths


def test_dependency_review_scopes_license_exception_to_reviewed_release() -> None:
    workflow = yaml.load(
        read_text(".github", "workflows", "dependency-review.yml"),
        Loader=yaml.BaseLoader,
    )
    job = workflow["jobs"]["dependency-review"]
    review = next(
        step
        for step in job["steps"]
        if step.get("uses", "").startswith("actions/dependency-review-action@")
    )
    inputs = review["with"]
    exceptions = {
        package.strip()
        for package in inputs.get("allow-dependencies-licenses", "").split(",")
        if package.strip()
    }

    assert exceptions == {"pkg:pypi/typing-extensions"}
    lockfile = tomllib.loads(read_text("uv.lock"))
    reviewed_versions = {
        package["version"]
        for package in lockfile["package"]
        if package["name"] == "typing-extensions"
    }
    assert reviewed_versions == {"4.16.0"}, (
        "Re-review the typing-extensions license exception when its version changes"
    )
    allowed_licenses = {
        license.strip() for license in inputs["allow-licenses"].split(",")
    }
    assert "PSF-2.0" in allowed_licenses
    assert "GPL" not in inputs["allow-licenses"]
    assert inputs["fail-on-severity"] == "high"
    assert inputs.get("license-check", "true") == "true"
    assert inputs.get("vulnerability-check", "true") == "true"
    assert inputs.get("warn-only", "false") == "false"
    assert review.get("continue-on-error", "false") == "false"
    assert job.get("continue-on-error", "false") == "false"

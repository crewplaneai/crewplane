from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

from markdown_it import MarkdownIt
from release import build, homebrew, publish, smoke
from release.state import (
    CommandRunner,
    ReleaseError,
    ReleaseStatus,
    command_exists,
    derive_release_state,
    exit_with_error,
    fail_if_generated_metadata_stale,
    inspect_git_state,
    is_tag_only_missing_error,
    print_state,
    publishing_git_issues,
    query_registry_state,
    read_formula_state,
    read_manifest,
    read_release_context,
    verify_formula_state_for_release,
    verify_git_tag_state,
)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Crewplane local release tool.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command in (
        "prepare",
        "release-artifacts",
        "check",
        "confirm",
        "package-build",
        "package-check",
        "package-wheelhouse",
        "install-smoke-pip",
        "install-smoke-uv",
        "install-smoke-pipx",
        "install-smoke",
        "install-script-smoke",
        "npm-pack",
        "npm-smoke",
        "brew-smoke",
        "install-check",
        "changelog-check",
    ):
        subparsers.add_parser(command)
    for command in (
        "verify-complete",
        "github-release-plan",
    ):
        verify_parser = subparsers.add_parser(command)
        verify_parser.add_argument(
            "--expected-tag",
            help="The tag expected by the release workflow. Must match context.version.tag.",
        )
    resources_parser = subparsers.add_parser(
        "homebrew-resources", help="Sync Homebrew resource pins from uv.lock."
    )
    resources_parser.add_argument(
        "--check", action="store_true", help="Report drift without editing the formula."
    )
    homebrew_formula_parser = subparsers.add_parser("homebrew-formula")
    homebrew_formula_parser.add_argument("--expected-tag", required=True)
    for command in ("publish-pypi", "publish-npm", "finalize"):
        command_parser = subparsers.add_parser(command)
        command_parser.add_argument("--execute", action="store_true")
    homebrew_pr_parser = subparsers.add_parser("publish-homebrew-pr")
    homebrew_pr_parser.add_argument("--expected-tag", required=True)
    homebrew_pr_parser.add_argument("--source-commit", required=True)
    homebrew_pr_parser.add_argument("--tap-root", type=Path, required=True)
    homebrew_pr_parser.add_argument("--execute", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    runner = CommandRunner()
    root = Path.cwd()
    try:
        return dispatch(args, root, runner)
    except (ReleaseError, subprocess.TimeoutExpired) as error:
        return exit_with_error(error)


def dispatch(args: argparse.Namespace, root: Path, runner: CommandRunner) -> int:
    command = args.command
    if command == "prepare":
        build.prepare_release(root, runner)
        return 0
    if command == "release-artifacts":
        build.release_artifacts(root, runner)
        return 0
    if command == "check":
        return release_check(root, runner)
    if command == "verify-complete":
        return publish.verify_complete_release(root, runner, args.expected_tag)
    if command == "github-release-plan":
        publish.print_github_release_plan(root, runner, args.expected_tag)
        return 0
    if command == "homebrew-resources":
        homebrew.sync_formula_resources(root, check_only=args.check)
        return 0
    if command == "homebrew-formula":
        homebrew.prepare_formula(root, args.expected_tag)
        return 0
    if command == "confirm":
        publish.confirm_release(root)
        return 0
    if command == "publish-pypi":
        return publish.publish_pypi(root, runner, bool(args.execute))
    if command == "publish-npm":
        return publish.publish_npm(root, runner, bool(args.execute))
    if command == "finalize":
        return publish.finalize_release(root, runner, bool(args.execute))
    if command == "publish-homebrew-pr":
        options = homebrew.HomebrewPrOptions(
            expected_tag=args.expected_tag,
            source_commit=args.source_commit,
            tap_root=args.tap_root,
            execute=bool(args.execute),
        )
        return homebrew.publish_formula_pull_request(root, runner, options)
    if command == "package-build":
        build.package_build(root, runner)
        return 0
    if command == "package-check":
        build.package_check(root, runner)
        return 0
    if command == "package-wheelhouse":
        build.package_wheelhouse(root, runner)
        return 0
    if command == "install-smoke-pip":
        smoke.install_smoke_pip(root, runner)
        return 0
    if command == "install-smoke-uv":
        smoke.install_smoke_uv(root, runner)
        return 0
    if command == "install-smoke-pipx":
        smoke.install_smoke_pipx(root, runner)
        return 0
    if command == "install-smoke":
        smoke.install_smoke(root, runner)
        return 0
    if command == "install-script-smoke":
        smoke.install_script_smoke(root, runner)
        return 0
    if command == "npm-pack":
        build.npm_pack(root, runner)
        return 0
    if command == "npm-smoke":
        smoke.npm_smoke(root, runner)
        return 0
    if command == "brew-smoke":
        smoke.brew_smoke(root, runner)
        return 0
    if command == "install-check":
        smoke.install_check(root, runner)
        return 0
    if command == "changelog-check":
        changelog_check(root)
        return 0
    raise AssertionError(f"unhandled command: {command}")


def release_check(root: Path, runner: CommandRunner) -> int:
    context = read_release_context(root)
    manifest = read_manifest(root)
    pypi, npm = query_registry_state(context)
    formula = read_formula_state(context)
    git = inspect_git_state(context, runner)
    state = derive_release_state(context, pypi, npm, formula, git, manifest)
    if pypi.exists:
        plugin_issues = publish.plugin_publication_issues(context, manifest)
        if plugin_issues:
            raise ReleaseError(
                "Plugin publication is incomplete: " + "; ".join(plugin_issues)
            )
    print_state(state)
    if state.status == ReleaseStatus.COMPLETE:
        print(
            "Release already fully published and verified; no pre-publish checks needed."
        )
        return 0
    if state.status == ReleaseStatus.PARTIAL:
        formula_issues = verify_formula_state_for_release(context, formula, manifest)
        tag_issues = verify_git_tag_state(git)
        if (
            pypi.exists
            and npm.exists
            and npm.latest == context.version.npm
            and not formula_issues
            and is_tag_only_missing_error(tag_issues)
            and is_tag_only_missing_error(list(state.reasons))
        ):
            print(
                "Release registries are published and Git tag is missing; pre-publish checks are not needed."
            )
            return 0
    if state.status in {ReleaseStatus.PARTIAL, ReleaseStatus.BLOCKED}:
        return 1
    git_issues = publishing_git_issues(git, allow_existing_tag=False)
    if git_issues:
        raise ReleaseError(
            "release validation is blocked by Git state:\n  " + "\n  ".join(git_issues)
        )
    fail_if_generated_metadata_stale(context, manifest)
    changelog_check(root)
    run_pre_publish_checks(root, runner)
    build.bind_release_manifest(context, manifest, git.head_commit, runner)
    return 0


def run_pre_publish_checks(root: Path, runner: CommandRunner) -> None:
    if not command_exists("npm"):
        raise ReleaseError("npm is required to validate prepared release artifacts")
    runner.run(["make", "check"], cwd=root)
    smoke.install_check(root, runner)


def changelog_check(root: Path) -> None:
    context = read_release_context(root)
    text = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    version = re.escape(context.version.project)
    version_heading = re.compile(rf"^(?:\[{version}\]|{version})(?:[ \t]+.*)?$")
    tokens = MarkdownIt("commonmark").parse(text)
    has_version_heading = any(
        opening.type == "heading_open"
        and opening.tag == "h2"
        and opening.level == 0
        and opening.markup == "##"
        and inline.type == "inline"
        and version_heading.fullmatch(
            "".join(child.content for child in inline.children or ())
        )
        for opening, inline in zip(tokens, tokens[1:], strict=False)
    )
    if not has_version_heading:
        raise ReleaseError(
            f"CHANGELOG.md does not contain a section for {context.version.project}. "
            "Changelog content is still reviewed manually."
        )


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

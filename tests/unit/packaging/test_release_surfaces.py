import json
import os
import re
import shlex
import sys
import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.version import Version

from scripts.release import state
from tests.helpers.isolated_git import IsolatedGit
from tests.helpers.processes import run_process
from tests.unit.packaging.release_surfaces_support import (
    AUTHORED_VERSION,
    PACKAGE_NAME,
    REPOSITORY_URL,
    ROOT,
    extract_python_floor_from_pyproject,
    load_pyproject,
    read_text,
    repo_path,
)

NORMALIZED_VERSION = str(Version(AUTHORED_VERSION))


CLI_COMMAND = "crewplane"


IMPORT_PACKAGE = "crewplane"


def parse_requirement_map(requirements: list[str]) -> dict[str, Requirement]:
    return {
        requirement.name: requirement for requirement in map(Requirement, requirements)
    }


def has_lower_bound(requirement: Requirement) -> bool:
    return any(spec.operator in {">", ">="} for spec in requirement.specifier)


def load_uv_lock() -> dict[str, object]:
    return tomllib.loads(read_text("uv.lock"))


def load_npm_package() -> dict[str, object]:
    return json.loads(read_text("packaging", "npm", "package.json"))


def make_target_body(target: str) -> str:
    makefile = read_text("Makefile")
    match = re.search(
        rf"^{re.escape(target)}:.*?(?=^[A-Za-z0-9_.-]+:|\Z)",
        makefile,
        re.MULTILINE | re.DOTALL,
    )
    assert match is not None
    return match.group(0)


def test_python_distribution_metadata_reserves_crewplane_name() -> None:
    pyproject = load_pyproject()
    project = pyproject["project"]
    assert project["name"] == CLI_COMMAND
    assert project["license"] == "Apache-2.0"

    scripts = project["scripts"]
    assert scripts == {CLI_COMMAND: "crewplane.cli.app:app"}

    urls = project["urls"]
    assert urls["Repository"] == REPOSITORY_URL
    assert urls["Issues"] == f"{REPOSITORY_URL}/issues"
    assert urls["Documentation"] == f"{REPOSITORY_URL}/blob/master/docs/index.md"

    build_system = pyproject["build-system"]
    build_system_requirements = parse_requirement_map(build_system["requires"])
    hatchling_requirement = build_system_requirements["hatchling"]
    assert any(spec.operator == "==" for spec in hatchling_requirement.specifier)
    assert build_system["build-backend"] == "hatchling.build"

    wheel_config = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]
    assert wheel_config["packages"] == [f"src/{IMPORT_PACKAGE}"]
    assert (
        f"src/{IMPORT_PACKAGE}/resources/memory/release-profile.json"
        in wheel_config["include"]
    )

    sdist_config = pyproject["tool"]["hatch"]["build"]["targets"]["sdist"]
    assert set(sdist_config["only-include"]) == {
        "LICENSE",
        "README.md",
        "pyproject.toml",
        f"src/{IMPORT_PACKAGE}",
        "plugins/crewplane-ollama",
    }
    assert "include" not in sdist_config

    dev_dependencies = parse_requirement_map(project["optional-dependencies"]["dev"])
    for name in ("build", "twine"):
        assert has_lower_bound(dev_dependencies[name])

    dependencies = parse_requirement_map(project["dependencies"])
    for name in ("typer", "click", "shellingham", "packaging", "rich"):
        assert has_lower_bound(dependencies[name])
    assert not dependencies["typer"].extras


def test_standard_install_requires_the_official_ollama_plugin() -> None:
    dependencies = parse_requirement_map(load_pyproject()["project"]["dependencies"])
    plugin = tomllib.loads(
        (ROOT / "plugins/crewplane-ollama/pyproject.toml").read_text(encoding="utf-8")
    )["project"]
    requirement = dependencies[plugin["name"]]
    assert Version(plugin["version"]) in requirement.specifier
    assert requirement.marker is None


def test_uv_lock_tracks_editable_crewplane_package() -> None:
    lock = load_uv_lock()
    editable_packages = [
        package
        for package in lock["package"]
        if package.get("source") == {"editable": "."}
    ]
    assert len(editable_packages) == 1

    package = editable_packages[0]
    assert package["name"] == PACKAGE_NAME
    assert package["version"] == NORMALIZED_VERSION

    dev_dependencies = {
        dependency["name"] for dependency in package["optional-dependencies"]["dev"]
    }
    assert {"build", "pytest", "ruff", "twine"} <= dev_dependencies
    assert {"name": "packaging"} in package["dependencies"]


def test_memory_extra_is_one_pinned_lightweight_closure() -> None:
    project = load_pyproject()["project"]
    numerical = {"onnxruntime", "onnx", "tokenizers", "numpy"}
    removed = {"torch", "transformers", "safetensors", "sentencepiece"}
    core = parse_requirement_map(project["dependencies"])
    memory = parse_requirement_map(project["optional-dependencies"]["memory"])
    assert set(memory) == numerical
    assert not (numerical | removed).intersection(core)
    assert all(
        len(requirement.specifier) == 1
        and next(iter(requirement.specifier)).operator == "=="
        and requirement.marker is None
        and not requirement.extras
        for requirement in memory.values()
    )
    packages = load_uv_lock()["package"]
    # Include all platform branches, not merely this interpreter's resolution.
    assert not removed.intersection(package["name"] for package in packages)
    by_name = {package["name"]: package for package in packages}
    pending = list(core) + list(memory)
    closure = set()
    while pending:
        name = pending.pop()
        if name in closure:
            continue
        closure.add(name)
        for package in packages:
            if package["name"] == name:
                pending.extend(item["name"] for item in package.get("dependencies", []))
    assert not removed.intersection(closure)
    for name, requirement in memory.items():
        assert Version(by_name[name]["version"]) in requirement.specifier


def test_pytest_isolation_and_plugin_dependencies() -> None:
    pyproject = load_pyproject()
    config = pyproject["tool"]["pytest"]["ini_options"]
    assert Version(config["minversion"]) >= Version("9.1")
    assert {"-ra", "--import-mode=importlib", "--disable-plugin-autoload"} <= set(
        config["addopts"]
    )
    optional = pyproject["project"]["optional-dependencies"]
    pytest_requirement = parse_requirement_map(optional["dev"])["pytest"]
    assert has_lower_bound(pytest_requirement)
    assert "9.0" not in pytest_requirement.specifier
    assert "pytest-randomly" in parse_requirement_map(optional["stress"])
    assert "pytest-xdist" in parse_requirement_map(optional["dev"])
    assert pyproject["tool"]["coverage"]["run"]["patch"] == ["subprocess"]


def test_make_test_runs_full_suite_and_separate_coverage_gates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MAKEFLAGS", "-- TEST_PROFILE=nightly")
    monkeypatch.setenv("TEST_PROFILE", "pr-314")
    monkeypatch.setenv("TEST_ARGS", "--workers 3")
    environment = {
        key: value
        for key, value in os.environ.items()
        if key
        not in {
            "MAKEFLAGS",
            "MAKEOVERRIDES",
            "MAKELEVEL",
            "MFLAGS",
            "TEST_PROFILE",
            "TEST_ARGS",
            "STATEMENT_COVERAGE_FLOOR",
            "BRANCH_COVERAGE_FLOOR",
        }
    }
    result = run_process(
        ["make", "--no-print-directory", "-n", "test", f"PYTHON={sys.executable}"],
        cwd=ROOT,
        env=environment,
        check=True,
    )
    commands = [shlex.split(line) for line in result.stdout.splitlines()]
    (command,) = commands
    assert command[:4] == ["uv", "run", "--locked", "--extra"]
    assert "scripts/run_tests.py" in command
    assert command[command.index("--profile") + 1] == "local"
    assert "-k" not in command
    assert not any(token.startswith("tests/") for token in command)
    assert "--statement-floor" not in command
    assert "--branch-floor" not in command
    makefile = read_text("Makefile")
    assert "HAVE_UV" not in makefile
    assert "pip install -e" not in makefile
    assert "uv sync --locked" in makefile
    assert "$(COVERAGE_REPORT)" in makefile


@pytest.mark.parametrize("script", ["example", "mismatch"])
def test_makefile_checks_the_project_name_against_the_cli(
    tmp_path: Path, script: str
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nname = "example"\n[project.scripts]\n{script} = "example:main"\n',
        encoding="utf-8",
    )
    result = run_process(
        [
            "make",
            "-n",
            "-f",
            str(ROOT / "Makefile"),
            "uninstall",
            f"PYTHON={shlex.quote(sys.executable)}",
        ],
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"]},
    )
    if script == "mismatch":
        assert result.returncode != 0
        assert "package name" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert "example" in shlex.split(result.stdout)


def test_makefile_delegates_release_targets_to_release_tool() -> None:
    makefile = read_text("Makefile")
    assert "RUN_RELEASE = $(RUN_PYTHON) scripts/release.py" in makefile
    assert "packaging/release_checks.py" not in makefile
    expected_delegations = {
        "release-prepare": "prepare",
        "release-check": "check",
        "release-confirm": "confirm",
        "release-pypi": "publish-pypi --execute",
        "release-npm": "publish-npm --execute",
    }
    for target, command in expected_delegations.items():
        assert f"$(RUN_RELEASE) {command}" in make_target_body(target)
    release = make_target_body("release")
    assert "$(MAKE) release-pypi" in release
    assert "$(MAKE) release-npm" in release
    assert "$(RUN_RELEASE) finalize --execute" in release


def test_release_script_exposes_stateful_commands() -> None:
    result = run_process(
        [sys.executable, str(repo_path("scripts", "release.py")), "--help"], check=True
    )
    for command in (
        "prepare",
        "release-artifacts",
        "check",
        "verify-complete",
        "github-release-plan",
        "homebrew-formula",
        "publish-homebrew-pr",
        "publish-pypi",
        "publish-npm",
        "finalize",
    ):
        assert command in result.stdout


def test_npm_wrapper_metadata_pins_python_package() -> None:
    package = load_npm_package()
    assert package["name"] == PACKAGE_NAME
    assert package["version"] == AUTHORED_VERSION
    assert package["repository"]["url"] == f"git+{REPOSITORY_URL}.git"
    assert package["bin"] == {CLI_COMMAND: "bin/crewplane.js"}
    assert package["scripts"]["postinstall"] == "node scripts/postinstall.js"
    assert package["crewplane"]["pythonPackage"] == PACKAGE_NAME
    assert package["crewplane"]["pythonPackageVersion"] == AUTHORED_VERSION
    assert package["crewplane"]["pythonConsoleCommand"] == CLI_COMMAND


def test_homebrew_formula_matches_release_metadata_and_locked_resources() -> None:
    context = state.read_release_context(ROOT)
    assert state.verify_homebrew_formula(context, manifest=None) == []

    formula = state.read_formula_state(context)
    build_resources = state.declared_homebrew_build_resources(context)
    requirements = load_pyproject()["build-system"]["requires"]
    assert parse_requirement_map(requirements).keys() <= build_resources
    assert build_resources <= formula.resource_specs.keys()
    assert formula.sha256 != "0" * 64
    for url, checksum in formula.resource_specs.values():
        assert url.startswith("https://")
        assert checksum != "0" * 64

    text = formula.path.read_text(encoding="utf-8")
    assert f'depends_on "python@{extract_python_floor_from_pyproject()}"' in text
    assert f'license "{load_pyproject()["project"]["license"]}"' in text


def test_homebrew_pyyaml_build_uses_pinned_universal_wheels() -> None:
    context = state.read_release_context(ROOT)
    build_tools = {"cython", "setuptools"}
    assert build_tools <= state.declared_homebrew_build_resources(context)

    resources = state.read_formula_state(context).resource_specs
    for name in build_tools:
        url, _ = resources[name]
        assert url.endswith("-py3-none-any.whl")

    formula = read_text("packaging", "homebrew", "Formula", "crewplane.rb")
    assert 'venv.pip_install resource("pyyaml"), build_isolation: false' in formula
    assert 'installed_resources = build_resources + ["pyyaml"]' in formula


def test_git_ignores_release_artifacts_but_tracks_npm_scripts(
    tmp_path: Path, isolated_git: IsolatedGit
) -> None:
    isolated_git.run(tmp_path, "init")
    (tmp_path / ".gitignore").write_bytes((ROOT / ".gitignore").read_bytes())
    artifacts = [
        ".release/npm/crewplane.tgz",
        ".release-manifests/manifest.json",
        "release-manifest.json",
        "release-manifest.test.json",
        "build-manifest.json",
        "build-manifest.test.json",
        "crewplane.build-manifest.json",
        "dist/crewplane.whl",
        "src/crewplane.egg-info/PKG-INFO",
    ]
    ignored = isolated_git.run_text(
        tmp_path, "check-ignore", *artifacts, "packaging/npm/scripts/postinstall.js"
    )
    assert ignored.splitlines() == artifacts

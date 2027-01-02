from __future__ import annotations

import json
import subprocess
import sys
import urllib.error
from pathlib import Path
from types import ModuleType

import pytest

from scripts.release import build, state
from tests.unit.packaging.release_tool_support import (
    FakeRunner,
    append_uv_lock_package,
    constant,
    loaded_release_script,
    no_op,
    release_state_fixture,
    write_minimal_repo,
)


def test_release_version_maps_python_and_npm_versions() -> None:
    cases = {
        "1.2.3-alpha.4": ("1.2.3a4", "1.2.3-alpha.4"),
        "1.2.3b5": ("1.2.3b5", "1.2.3-beta.5"),
        "1.2.3rc6": ("1.2.3rc6", "1.2.3-rc.6"),
        "1.2.3.dev7": ("1.2.3.dev7", "1.2.3-dev.7"),
        "1.2.3.post8": ("1.2.3.post8", "1.2.3-post.8"),
    }
    for project_version, expected in cases.items():
        release = state.ReleaseVersion.from_project(project_version)
        assert (release.python, release.npm) == expected

    with pytest.raises(state.ReleaseError, match="local version identifiers"):
        state.ReleaseVersion.from_project("1.2.3+local")


def test_default_minimal_repo_version_maps_to_expected_npm_version(
    tmp_path: Path,
) -> None:
    write_minimal_repo(tmp_path)
    context = state.read_release_context(tmp_path)

    assert context.version.project == "1.2.3-alpha.4"
    assert context.version.python == "1.2.3a4"
    assert context.version.npm == "1.2.3-alpha.4"


def test_command_runner_reports_stdout_and_stderr_on_failure(tmp_path: Path) -> None:
    runner = state.CommandRunner()

    with pytest.raises(state.ReleaseError) as caught:
        runner.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys; "
                    "print('visible stdout'); "
                    "print('visible stderr', file=sys.stderr); "
                    "raise SystemExit(7)"
                ),
            ],
            cwd=tmp_path,
        )

    message = str(caught.value)
    assert "stdout:\nvisible stdout" in message
    assert "stderr:\nvisible stderr" in message


@pytest.mark.parametrize("stdout_size", [0, 14000])
def test_command_runner_preserves_crash_header_and_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stdout_size: int
) -> None:
    stdout = "build started\n" + "x" * stdout_size + "\nbuild finished"
    stderr = "[BUG] interpreter crash\n" + "memory map\n" * 2000
    stderr += "Crashed while printing bug report"
    monkeypatch.setattr(
        state.state_types.subprocess,
        "run",
        constant(subprocess.CompletedProcess(["brew"], -6, stdout, stderr)),
    )

    with pytest.raises(state.ReleaseError) as caught:
        state.CommandRunner().run(["brew"], cwd=tmp_path)

    message = str(caught.value)
    assert "stdout:\nbuild started" in message
    assert "build finished" in message
    assert "stderr:\n[BUG] interpreter crash" in message
    assert "Crashed while printing bug report" in message
    assert "output truncated" in message
    output = message.removeprefix("command failed (-6): brew: ")
    assert len(output) <= state.state_types.COMMAND_FAILURE_OUTPUT_LIMIT


def test_command_runner_redacts_credentials_from_failure(
    tmp_path: Path,
) -> None:
    runner = state.CommandRunner()

    with pytest.raises(state.ReleaseError) as caught:
        runner.run(
            [
                sys.executable,
                "-c",
                "raise SystemExit(7)",
                "--password",
                "pypi-secret",
                "--//registry.npmjs.org/:_authToken=npm-secret",
                "--otp=123456",
                "-pattached-secret",
                "--_authToken=generic-secret",
            ],
            cwd=tmp_path,
        )

    message = str(caught.value)
    assert "pypi-secret" not in message
    assert "npm-secret" not in message
    assert "123456" not in message
    assert "attached-secret" not in message
    assert "generic-secret" not in message
    assert message.count("<redacted>") == 5


def test_command_runner_redacts_adjacent_secret_options(tmp_path: Path) -> None:
    secret = "nested-secret"

    with pytest.raises(state.ReleaseError) as caught:
        state.CommandRunner().run(
            [
                sys.executable,
                "-c",
                "raise SystemExit(7)",
                "-p",
                "--otp",
                secret,
            ],
            cwd=tmp_path,
        )

    assert secret not in str(caught.value)


@pytest.mark.parametrize(
    ("status_code", "error_type"),
    (
        (408, state.RetryableRegistryError),
        (429, state.RetryableRegistryError),
        (503, state.RetryableRegistryError),
        (400, state.ReleaseError),
    ),
)
def test_registry_http_errors_are_classified_for_retry(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    error_type: type[state.ReleaseError],
) -> None:
    raised_error: urllib.error.HTTPError | None = None

    def fail_request(*args, **kwargs):
        nonlocal raised_error
        del args, kwargs
        raised_error = urllib.error.HTTPError(
            "https://registry.example.test/package",
            status_code,
            "failure",
            None,
            None,
        )
        raise raised_error

    monkeypatch.setattr(state.state_types.urllib.request, "urlopen", fail_request)

    with pytest.raises(state.ReleaseError) as caught:
        state.fetch_registry_json("https://registry.example.test/package")

    assert type(caught.value) is error_type
    assert raised_error is not None
    assert raised_error.closed


def test_failed_release_script_load_restores_import_state(tmp_path: Path) -> None:
    imported_module_name = "_release_load_side_effect"
    (tmp_path / f"{imported_module_name}.py").write_text(
        "VALUE = 'loaded'\n",
        encoding="utf-8",
    )
    failing_script = tmp_path / "release_failure.py"
    failing_script.write_text(
        f"import {imported_module_name}\nraise RuntimeError('load failed')\n",
        encoding="utf-8",
    )
    original_path = sys.path.copy()
    original_modules = set(sys.modules)

    with (
        pytest.raises(RuntimeError, match="load failed"),
        loaded_release_script(failing_script),
    ):
        pytest.fail("the failing module must not load")

    assert sys.path == original_path
    assert set(sys.modules) == original_modules
    assert imported_module_name not in sys.modules


def test_release_script_load_masks_and_restores_ambient_release_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ambient_release = ModuleType("release")
    ambient_release.VALUE = "ambient"
    monkeypatch.setitem(sys.modules, "release", ambient_release)
    original_path = sys.path.copy()
    original_modules = set(sys.modules)

    with loaded_release_script() as release_script:
        assert release_script.dispatch.__module__ == release_script.__name__
        assert sys.modules["release"] is not ambient_release

    assert sys.path == original_path
    assert set(sys.modules) == original_modules
    assert sys.modules["release"] is ambient_release


def test_metadata_sync_refreshes_and_reads_back_generated_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_minimal_repo(tmp_path)
    monkeypatch.setattr(state.state_sync, "command_exists", lambda name: name == "uv")

    context = state.read_release_context(tmp_path)
    runner = FakeRunner()
    state.sync_generated_metadata(context, runner)

    assert ("uv", "lock") in runner.commands
    package = json.loads((tmp_path / "packaging" / "npm" / "package.json").read_text())
    assert package["version"] == context.version.npm
    assert package["crewplane"]["pythonPackageVersion"] == context.version.project
    assert "crewplane@alpha" not in (tmp_path / "README.md").read_text(encoding="utf-8")
    assert "crewplane/main/install.sh" not in (
        tmp_path / "docs" / "getting-started" / "installation.md"
    ).read_text(encoding="utf-8")
    formula = (
        tmp_path / "packaging" / "homebrew" / "Formula" / "crewplane.rb"
    ).read_text(encoding="utf-8")
    assert f'version "{context.version.npm}"' in formula
    assert 'branch: "master"' in formula
    assert not state.verify_generated_metadata(context, None)

    state.sync_generated_metadata(context, runner)
    assert not state.verify_generated_metadata(context, None)


def test_sync_updates_all_formula_resource_pins_from_uv_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_minimal_repo(tmp_path)
    formula = (
        tmp_path / "packaging" / "homebrew" / "Formula" / "crewplane.rb"
    ).read_text(encoding="utf-8")
    formula = formula.replace(
        '  resource "typer" do\n'
        '    url "https://example.com/typer-0.0.0.tar.gz"\n'
        '    sha256 "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"\n'
        "  end",
        '  resource "typer" do\n'
        '    url "https://example.com/typer-0.0.0.tar.gz"\n'
        '    sha256 "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"\n'
        "  end\n"
        '  resource "mdurl" do\n'
        '    url "https://example.com/mdurl-stale.tar.gz"\n'
        '    sha256 "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"\n'
        "  end",
    )
    (tmp_path / "packaging" / "homebrew" / "Formula" / "crewplane.rb").write_text(
        formula, encoding="utf-8"
    )
    append_uv_lock_package(
        tmp_path,
        "mdurl",
        "https://example.com/mdurl-new.tar.gz",
        "d" * 64,
    )

    monkeypatch.setattr(state.state_sync, "command_exists", lambda name: name == "uv")

    original_refresh_uv_lock = state.state_sync.refresh_uv_lock

    def refresh_with_mdurl(context: state.ReleaseContext, runner: FakeRunner) -> None:
        original_refresh_uv_lock(context, runner)
        append_uv_lock_package(
            tmp_path,
            "mdurl",
            "https://example.com/mdurl-new.tar.gz",
            "d" * 64,
        )

    monkeypatch.setattr(state.state_sync, "refresh_uv_lock", refresh_with_mdurl)

    context = state.read_release_context(tmp_path)
    issues = state.verify_homebrew_formula(context, manifest=None)
    assert "Homebrew formula resource mdurl does not match uv.lock pins" in issues

    runner = FakeRunner()
    state.sync_generated_metadata(context, runner)

    formula = (
        tmp_path / "packaging" / "homebrew" / "Formula" / "crewplane.rb"
    ).read_text(encoding="utf-8")
    assert "https://example.com/mdurl-new.tar.gz" in formula


def test_homebrew_resource_command_repairs_lock_drift_without_release_preparation(
    tmp_path: Path,
    release_script: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    context, manifest, formula, _ = release_state_fixture(tmp_path)
    state.sync_homebrew_formula_metadata(context, formula.sha256)
    expected = formula.path.read_bytes()
    stale = expected.replace(b"typer-0.0.0.tar.gz", b"typer-old.tar.gz")
    stale = stale.replace(b"e" * 64, b"1" * 64)
    formula.path.write_bytes(stale)
    lock = tmp_path / "uv.lock"
    locked = lock.read_bytes()
    monkeypatch.chdir(tmp_path)

    assert release_script.main(["homebrew-resources", "--check"]) == 1
    assert "typer does not match uv.lock pins" in capsys.readouterr().err
    assert formula.path.read_bytes() == stale

    assert release_script.main(["homebrew-resources"]) == 0
    assert formula.path.read_bytes() == expected
    assert lock.read_bytes() == locked
    assert state.verify_homebrew_formula(context, manifest) == []
    assert release_script.main(["homebrew-resources", "--check"]) == 0
    assert release_script.main(["homebrew-resources"]) == 0
    assert formula.path.read_bytes() == expected


@pytest.mark.parametrize(
    ("reference", "marker", "helper"),
    [
        pytest.param(
            'name = "trove-classifiers"', "sys_platform == 'win32'", "", id="direct"
        ),
        pytest.param(
            'name = "build-helper"',
            "sys_platform == 'win32'",
            'dependencies = [{ name = "trove-classifiers" }]',
            id="parent",
        ),
        pytest.param(
            'name = "build-helper", extra = ["build"]',
            "sys_platform == 'win32'",
            'optional-dependencies = { build = [{ name = "trove-classifiers" }] }',
            id="windows-only-extra",
        ),
        pytest.param(
            'name = "build-helper"',
            "sys_platform != 'linux'",
            """dependencies = [{ name = "trove-classifiers", marker = "sys_platform != 'darwin'" }]""",
            id="incompatible-platforms",
        ),
    ],
)
def test_homebrew_build_pin_requires_a_matching_dependency_path(
    tmp_path: Path,
    release_script: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    reference: str,
    marker: str,
    helper: str,
) -> None:
    context, _, formula, _ = release_state_fixture(tmp_path)
    formula.path.write_text(
        formula.path.read_text(encoding="utf-8").removesuffix("end\n")
        + f"""  resource "trove-classifiers" do
    url "https://example.com/old.whl"
    sha256 "{"a" * 64}"
  end
  def install
    build_resources = %w[trove-classifiers]
  end
end
""",
        encoding="utf-8",
        newline="\n",
    )
    state.sync_homebrew_formula_metadata(context, formula.sha256)
    original = formula.path.read_bytes()
    url = "https://example.com/trove_classifiers-0.0.0-py3-none-any.whl"
    append_uv_lock_package(tmp_path, "trove-classifiers", url, "b" * 64)
    lock = tmp_path / "uv.lock"
    restricted = f'{{ {reference}, marker = "{marker}" }}'
    groups = f"stress = [{restricted}]"
    if "extra" in reference:
        groups += ', dev = [{ name = "build-helper" }]'
    text = lock.read_text(encoding="utf-8").replace(
        'name = "crewplane"\n',
        f'name = "crewplane"\noptional-dependencies = {{ {groups} }}\n',
    )
    if helper:
        text += f'\n[[package]]\nname = "build-helper"\n{helper}\n'
    lock.write_text(text, encoding="utf-8", newline="\n")
    monkeypatch.chdir(tmp_path)

    assert release_script.main(["homebrew-resources", "--check"]) == 0
    assert release_script.main(["homebrew-resources"]) == 0
    assert formula.path.read_bytes() == original

    linux = f"""{{ {reference}, marker = "sys_platform == 'linux'" }}"""
    lock.write_text(
        text.replace(restricted, f"{restricted}, {linux}"),
        encoding="utf-8",
        newline="\n",
    )
    assert release_script.main(["homebrew-resources", "--check"]) == 1
    assert release_script.main(["homebrew-resources"]) == 0
    pin = state.read_formula_state(context).resource_specs["trove-classifiers"]
    assert pin == (url, "b" * 64)


def test_homebrew_resource_command_rejects_conflicting_pins(
    tmp_path: Path,
    release_script: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    context, _, formula, _ = release_state_fixture(tmp_path)
    state.sync_homebrew_formula_metadata(context, formula.sha256)
    original = formula.path.read_bytes()
    url, checksum = formula.resource_specs["hatchling"]
    append_uv_lock_package(tmp_path, "hatchling", url, checksum)
    monkeypatch.chdir(tmp_path)
    assert release_script.main(["homebrew-resources", "--check"]) == 0

    append_uv_lock_package(tmp_path, "hatchling", url, "1" * 64)
    for args in (["--check"], []):
        assert release_script.main(["homebrew-resources", *args]) == 1
        error = capsys.readouterr().err
        assert "conflicting pins for Homebrew resource hatchling" in error
        assert formula.path.read_bytes() == original


@pytest.mark.parametrize(
    ("first_marker", "other_markers", "expected_status"),
    [
        (
            "python_full_version < '3.14'",
            ["python_full_version >= '3.15'", "python_full_version == '3.14.*'"],
            0,
        ),
        ("python_full_version < '3.13.1'", ["python_full_version >= '3.13.1'"], 1),
        ("python_full_version <= '3.13.7'", ["python_full_version > '3.13.7'"], 1),
        ("python_full_version != '3.13.5'", ["python_full_version == '3.13.5'"], 1),
    ],
)
def test_homebrew_resources_check_all_patch_releases_of_the_formula_python(
    tmp_path: Path,
    release_script: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    first_marker: str,
    other_markers: list[str],
    expected_status: int,
) -> None:
    context, _, formula, _ = release_state_fixture(tmp_path)
    state.sync_homebrew_formula_metadata(context, formula.sha256)
    expected = formula.path.read_bytes()
    lock = tmp_path / "uv.lock"
    text = lock.read_text(encoding="utf-8").replace(
        'name = "typer"\n',
        f'name = "typer"\nresolution-markers = ["{first_marker}"]\n',
    )
    lock.write_text(
        text
        + f"""
[[package]]
name = "typer"
version = "1.0.0"
resolution-markers = {json.dumps(other_markers)}
dependencies = [{{ name = "other-dependency" }}]
sdist = {{ url = "https://example.com/typer-1.0.0.tar.gz", hash = "sha256:{"1" * 64}" }}
""",
        encoding="utf-8",
        newline="\n",
    )
    monkeypatch.chdir(tmp_path)

    for args in (["--check"], []):
        assert release_script.main(["homebrew-resources", *args]) == expected_status
        if expected_status == 1:
            error = capsys.readouterr().err
            assert "conflicting pins for Homebrew resource typer" in error
        assert formula.path.read_bytes() == expected


def test_homebrew_resource_command_reports_removed_dependency_before_writing(
    tmp_path: Path,
    release_script: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    context, _, formula, _ = release_state_fixture(tmp_path)
    state.sync_homebrew_formula_metadata(context, formula.sha256)
    original = formula.path.read_bytes()
    lock = tmp_path / "uv.lock"
    text = lock.read_text(encoding="utf-8").split('[[package]]\nname = "click"', 1)[0]
    text = text.replace('    { name = "click" },', "")
    text = text.replace("typer-0.0.0", "typer-1.0.0")
    lock.write_text(text, encoding="utf-8", newline="\n")
    monkeypatch.chdir(tmp_path)

    for args in (["--check"], []):
        assert release_script.main(["homebrew-resources", *args]) == 1
        error = capsys.readouterr().err
        assert "Homebrew resources missing from uv.lock: click" in error
        assert formula.path.read_bytes() == original


def test_formula_resource_sync_cleans_generated_blank_lines(
    tmp_path: Path,
) -> None:
    write_minimal_repo(tmp_path)
    formula_path = tmp_path / "packaging" / "homebrew" / "Formula" / "crewplane.rb"
    formula = formula_path.read_text(encoding="utf-8")
    formula = formula.replace(
        '  resource "typer" do\n'
        '    url "https://example.com/typer-0.0.0.tar.gz"\n'
        '    sha256 "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"\n'
        "  end",
        '  resource "typer" do\n'
        "\n"
        '    url "https://example.com/typer-0.0.0.tar.gz"\n'
        "\n"
        '    sha256 "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"\n'
        "\n"
        "  end",
    )
    formula_path.write_text(formula, encoding="utf-8")

    context = state.read_release_context(tmp_path)
    state.sync_homebrew_formula_metadata(context, "1" * 64)

    formula = formula_path.read_text(encoding="utf-8")
    assert (
        '  resource "typer" do\n'
        '    url "https://example.com/typer-0.0.0.tar.gz"\n'
        '    sha256 "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"\n'
        "  end"
    ) in formula


def test_metadata_sync_fails_when_required_npm_metadata_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_minimal_repo(tmp_path)
    (tmp_path / "packaging" / "npm" / "package.json").write_text(
        json.dumps({"name": "crewplane"}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(state.state_sync, "command_exists", lambda name: name == "uv")
    context = state.read_release_context(tmp_path)

    with pytest.raises(state.ReleaseError, match="missing crewplane metadata"):
        state.sync_generated_metadata(context, FakeRunner())


def test_prepare_refuses_existing_remote_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_minimal_repo(tmp_path)
    context = state.read_release_context(tmp_path)
    existing_pypi = state.PypiRelease(True, context.version.python, {})
    missing_npm = state.NpmRelease(False, "", "", "", "", "", "", "", "")
    monkeypatch.setattr(
        build, "query_registry_state", constant((existing_pypi, missing_npm))
    )

    with pytest.raises(state.ReleaseError, match="already exists on PyPI"):
        build.prepare_release(tmp_path, FakeRunner())


def test_prepare_builds_offline_wheelhouse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    context, manifest, _formula, _git = release_state_fixture(tmp_path)
    missing_releases = (
        state.PypiRelease(False, "", {}),
        state.NpmRelease(False, "", "", "", "", "", "", "", ""),
    )
    calls: list[str] = []

    def record_wheelhouse(_context: object, _runner: object) -> None:
        del _context, _runner
        calls.append("wheelhouse")

    monkeypatch.setattr(build, "read_release_context", constant(context))
    monkeypatch.setattr(build, "query_registry_state", constant(missing_releases))
    monkeypatch.setattr(build, "sync_generated_metadata", no_op)
    monkeypatch.setattr(build, "clean_release_outputs", no_op)
    monkeypatch.setattr(
        build, "build_release_artifacts", constant(dict(manifest.artifacts))
    )
    monkeypatch.setattr(build, "sync_homebrew_formula_metadata", no_op)
    monkeypatch.setattr(build, "write_release_manifest", constant(manifest))
    monkeypatch.setattr(build, "fail_if_generated_metadata_stale", no_op)
    monkeypatch.setattr(build, "build_wheelhouse", record_wheelhouse)

    build.prepare_release(tmp_path, FakeRunner())

    output = capsys.readouterr().out
    assert calls == ["wheelhouse"]
    assert "brew pr-pull" in output
    assert "Copy it to:" not in output
    assert "push the tap update" not in output


def test_release_artifact_build_does_not_download_wheelhouse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context, manifest, _formula, _git = release_state_fixture(tmp_path)

    def fail_wheelhouse_build(_context: object, _runner: object) -> None:
        del _context, _runner
        raise AssertionError("post-tag artifact builds must not download a wheelhouse")

    def identity(
        _path: Path, _root: Path, artifact_type: str
    ) -> state.ArtifactIdentity:
        del _path, _root
        return manifest.artifact(artifact_type)

    monkeypatch.setattr(build, "build_python_artifacts", no_op)
    monkeypatch.setattr(build, "run_twine_check", no_op)
    monkeypatch.setattr(
        build,
        "build_npm_artifact",
        constant(tmp_path / ".release" / "npm" / context.npm_filename),
    )
    monkeypatch.setattr(build, "build_wheelhouse", fail_wheelhouse_build)
    monkeypatch.setattr(build, "ensure_file", no_op)
    monkeypatch.setattr(build, "artifact_identity", identity)

    artifacts = build.build_release_artifacts(context, FakeRunner())

    assert artifacts == manifest.artifacts


def test_release_artifacts_rebuilds_from_committed_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context, manifest, _formula, _git = release_state_fixture(tmp_path)
    calls: list[tuple[str, bool | None]] = []

    def stale_check(
        context_arg: state.ReleaseContext, manifest_arg: state.ReleaseManifest | None
    ) -> None:
        assert context_arg == context
        calls.append(("stale-check", manifest_arg is None))

    def fail_registry_query(_context: state.ReleaseContext) -> object:
        del _context
        raise AssertionError("release-artifacts must not query registries")

    def fail_metadata_sync(_context: state.ReleaseContext, _runner: FakeRunner) -> None:
        del _context, _runner
        raise AssertionError("release-artifacts must not sync generated metadata")

    def clean_outputs(context_arg: state.ReleaseContext) -> None:
        assert context_arg == context
        calls.append(("clean", None))

    def build_artifacts(
        context_arg: state.ReleaseContext, runner_arg: FakeRunner
    ) -> dict[str, state.ArtifactIdentity]:
        assert context_arg == context
        assert isinstance(runner_arg, FakeRunner)
        calls.append(("build", None))
        return dict(manifest.artifacts)

    def write_manifest(
        context_arg: state.ReleaseContext,
        artifacts: dict[str, state.ArtifactIdentity],
        source_commit: str,
    ) -> state.ReleaseManifest:
        assert context_arg == context
        assert artifacts == manifest.artifacts
        assert source_commit == manifest.source_commit
        calls.append(("manifest", None))
        return manifest

    monkeypatch.setattr(build, "read_release_context", constant(context))
    monkeypatch.setattr(
        build, "read_clean_source_commit", constant(manifest.source_commit)
    )
    monkeypatch.setattr(build, "fail_if_generated_metadata_stale", stale_check)
    monkeypatch.setattr(build, "query_registry_state", fail_registry_query)
    monkeypatch.setattr(build, "sync_generated_metadata", fail_metadata_sync)
    monkeypatch.setattr(build, "clean_release_outputs", clean_outputs)
    monkeypatch.setattr(build, "build_release_artifacts", build_artifacts)
    monkeypatch.setattr(build, "write_release_manifest", write_manifest)

    build.release_artifacts(tmp_path, FakeRunner())

    assert calls == [
        ("stale-check", True),
        ("clean", None),
        ("build", None),
        ("manifest", None),
        ("stale-check", False),
    ]

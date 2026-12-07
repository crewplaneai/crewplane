"""Core CLI/preflight paths remain usable without numerical dependencies."""

import json
import os
import shutil
import sys
from pathlib import Path

import pytest

from tests.helpers.installed_package_assertions import package_environment
from tests.helpers.processes import run_process

ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize("mode", ["imports", "without_sqlite"])
def test_core_paths_never_import_or_discover_numerical_packages(
    tmp_path: Path, mode: str
) -> None:
    probe = tmp_path / "core_only_probe.py"
    shutil.copyfile(ROOT / "tests/fixtures/packaging" / probe.name, probe)
    project_parent = tmp_path
    if os.name == "posix":
        physical = tmp_path / "physical-temp"
        physical.mkdir()
        project_parent = tmp_path / "temp-alias"
        project_parent.symlink_to(physical, target_is_directory=True)
    result = run_process(
        [sys.executable, str(probe), str(project_parent / "project"), mode],
        cwd=tmp_path,
        env=package_environment(tmp_path / "environment"),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    receipt = json.loads(result.stdout)
    assert receipt["optional_imports"] == []
    assert receipt["mode"] == mode

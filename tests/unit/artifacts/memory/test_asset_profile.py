import platform
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from packaging.tags import Tag
from pydantic import ValidationError

from crewplane.artifacts.memory.asset_profile import (
    PinnedSource,
    ReleaseProfile,
    resolve_release_profile,
)
from crewplane.artifacts.memory.scoring_assets import prepare_assets
from tests.helpers.memory_asset_profile import write_release_bundle


@pytest.mark.parametrize(
    "platform_tag", ["manylinux_2_17_x86_64", "musllinux_1_2_x86_64"]
)
def test_runtime_selection_checks_wheel_compatibility_before_setup(
    tmp_path, monkeypatch, platform_tag
):
    monkeypatch.setattr(platform, "system", Mock(return_value="Linux"))
    monkeypatch.setattr(platform, "machine", Mock(return_value="x86_64"))
    data = write_release_bundle(tmp_path).model_dump(mode="json")
    lock = data["runtimes"][0]
    major, minor = map(int, lock["python_version"].split("."))
    monkeypatch.setattr(
        "crewplane.artifacts.memory.asset_profile.sys",
        SimpleNamespace(version_info=SimpleNamespace(major=major, minor=minor)),
    )
    interpreter = "cp" + lock["python_version"].replace(".", "")
    numpy = next(item for item in lock["packages"] if item["name"] == "numpy")
    wheel = f"numpy-{numpy['version']}-{interpreter}-{interpreter}-{platform_tag}.whl"
    numpy["path"] = f"wheelhouse/{wheel}"
    numpy["url"] = numpy["url"].rsplit("/", 1)[0] + "/" + wheel
    profile = ReleaseProfile.model_validate(data)
    host = "manylinux_2_17_x86_64"
    monkeypatch.setattr(
        "packaging.tags.sys_tags",
        Mock(
            return_value=(
                Tag("py3", "none", "any"),
                Tag(interpreter, interpreter, host),
            )
        ),
    )
    if platform_tag == host:
        assert profile.runtime_for_current_platform() == profile.runtimes[0]
    else:
        with pytest.raises(ValueError, match="wheel is incompatible"):
            profile.runtime_for_current_platform()


def test_profile_loader_requires_valid_packaged_metadata(tmp_path, monkeypatch):
    from crewplane.artifacts.memory import asset_profile

    monkeypatch.setattr(asset_profile, "files", Mock(return_value=tmp_path))
    resource = tmp_path / "resources/memory/release-profile.json"
    with pytest.raises(ValueError, match="lacks the authenticated"):
        resolve_release_profile()
    resource.parent.mkdir(parents=True)
    resource.write_bytes(b"{}")
    with pytest.raises(ValueError, match="Invalid packaged"):
        resolve_release_profile()
    expected = write_release_bundle(tmp_path / "fixture")
    resource.write_bytes(expected.model_dump_json().encode())
    assert resolve_release_profile() == expected


def test_profile_data_is_available_on_hosts_without_a_managed_runtime(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(platform, "system", Mock(return_value="Windows"))
    profile = write_release_bundle(tmp_path)
    assert (profile.runtimes[0].system, profile.runtimes[0].machine) == (
        "Linux",
        "x86_64",
    )
    with pytest.raises(ValueError, match="No trusted memory runtime"):
        profile.runtime_for_current_platform()


@pytest.mark.parametrize("path", ["../escape", "/absolute", "a//b", "a/./b", "a\\b"])
def test_source_rejects_unsafe_paths(path):
    with pytest.raises(ValidationError, match="canonical"):
        PinnedSource(
            path=path,
            url=f"https://example.invalid/{'a' * 40}/file",
            revision="a" * 40,
            size=0,
            sha256="0" * 64,
        )


@pytest.mark.parametrize(
    "url",
    [
        "http://example.invalid",
        "https://user:secret@example.invalid",
        "https://example.invalid/main/file",
    ],
)
def test_source_rejects_untrusted_urls(url):
    with pytest.raises(ValidationError):
        PinnedSource(path="file", url=url, revision="a" * 40, size=0, sha256="0" * 64)


def test_profile_requires_exact_sources_and_numerical_runtime(tmp_path: Path):
    profile = write_release_bundle(tmp_path)
    data = profile.model_dump(mode="json")
    data["sources"].pop()
    with pytest.raises(ValidationError, match="exactly match"):
        ReleaseProfile.model_validate(data)
    data = profile.model_dump(mode="json")
    data["runtimes"][0]["packages"][0]["version"] = "9.0"
    with pytest.raises(ValidationError, match="wheel filename"):
        ReleaseProfile.model_validate(data)
    package = data["runtimes"][0]["packages"][0]
    package["path"] = f"wheelhouse/{package['name']}-9.0-py3-none-any.whl"
    with pytest.raises(ValidationError, match="numerical identity"):
        ReleaseProfile.model_validate(data)


def test_passive_asset_verification_never_imports_onnx(tmp_path: Path, monkeypatch):
    profile = write_release_bundle(tmp_path)

    def forbid_import(name):
        raise AssertionError(f"optional import: {name}")

    monkeypatch.setattr(
        "crewplane.artifacts.memory.scoring_assets.importlib.import_module",
        forbid_import,
    )
    prepared = prepare_assets(tmp_path / "manifest.json")
    assert prepared.identity == profile.manifest.identity
    assert prepared.interpreter is None

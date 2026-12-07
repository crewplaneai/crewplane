"""Synthetic authenticated profiles for installer contracts, not release evidence."""

import base64
import hashlib
import json
import platform
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from crewplane.artifacts.memory.asset_profile import (
    PinnedSource,
    ReleaseProfile,
    RuntimeLock,
    RuntimePackage,
)
from crewplane.artifacts.memory.runtime_integrity import trusted_base_python
from crewplane.artifacts.memory.scoring_assets import AssetManifest
from tests.helpers.memory_scoring_assets import write_scoring_assets


def write_release_bundle(
    root: Path, matching_interpreter: bool = False
) -> ReleaseProfile:
    python_version = "3.13"
    if matching_interpreter:
        python_version = f"{sys.version_info.major}.{sys.version_info.minor}"
        if python_version not in {"3.13", "3.14"}:
            pytest.skip("Requires a Python 3.13 or 3.14 managed memory runtime.")
    manifest_path = write_scoring_assets(root)
    data = json.loads(manifest_path.read_bytes())
    versions = {
        "onnxruntime": "1.32.0",
        "onnx": "1.23.2",
        "numpy": "2.5.5",
        "tokenizers": "0.23.3",
    }
    for name, number in versions.items():
        data["identity"][f"{name}_version"] = number
    manifest = AssetManifest.model_validate(data)
    manifest_path.write_bytes(manifest.model_dump_json().encode())
    revision = "a" * 40
    sources = tuple(
        PinnedSource(
            path=f.path,
            size=f.size,
            sha256=f.sha256,
            revision=revision,
            url=f"https://example.invalid/{revision}/{f.path}",
        )
        for f in manifest.files
    )
    packages = []
    for name, number in versions.items():
        path = f"wheelhouse/{name}-{number}-py3-none-any.whl"
        wheel = root / path
        wheel.parent.mkdir(exist_ok=True)
        metadata = f"{name}-{number}.dist-info"
        contents = {
            f"{name}/__init__.py": b"# test fixture only\n",
            f"{metadata}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {number}\n".encode(),
            f"{metadata}/WHEEL": b"Wheel-Version: 1.0\nGenerator: fixture\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        }
        records = []
        for filename, content in contents.items():
            checksum = (
                base64.urlsafe_b64encode(hashlib.sha256(content).digest())
                .decode()
                .rstrip("=")
            )
            records.append(f"{filename},sha256={checksum},{len(content)}\n")
        contents[f"{metadata}/RECORD"] = (
            "".join(records) + f"{metadata}/RECORD,,\n"
        ).encode()
        with zipfile.ZipFile(wheel, "w") as archive:
            for filename, content in contents.items():
                entry = zipfile.ZipInfo(filename, date_time=(2020, 1, 1, 0, 0, 0))
                archive.writestr(entry, content)
        packages.append(
            RuntimePackage(
                name=name,
                version=number,
                path=path,
                size=wheel.stat().st_size,
                sha256=hashlib.sha256(wheel.read_bytes()).hexdigest(),
                url=f"https://example.invalid/{revision}/{path}",
                revision=revision,
            )
        )
    system = platform.system()
    runtime = RuntimeLock(
        system="Darwin" if system == "Darwin" else "Linux",
        machine=platform.machine() if system in {"Linux", "Darwin"} else "x86_64",
        python_version=python_version,
        packages=tuple(packages),
    )
    return ReleaseProfile(
        profile="test-only",
        manifest=manifest,
        sources=sources,
        runtimes=(runtime,),
        licenses=("fixture, not a license grant",),
        installed_bytes=1000000,
        staging_bytes=2000000,
    )


def install_fixture_runtime(generation: Path, runtime: RuntimeLock) -> None:
    """Populate an inert real venv directly for storage tests, not package acceptance."""
    subprocess.run(
        [
            str(trusted_base_python()),
            "-I",
            "-m",
            "venv",
            "--copies",
            "--without-pip",
            str(generation / "runtime"),
        ],
        check=True,
        timeout=30,
    )
    site = (
        generation / "runtime/lib" / f"python{runtime.python_version}" / "site-packages"
    )
    for package in runtime.packages:
        with zipfile.ZipFile(generation / package.path) as archive:
            archive.extractall(site)

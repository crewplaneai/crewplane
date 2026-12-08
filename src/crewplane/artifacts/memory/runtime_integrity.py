"""Read-only verification of installed code against retained pinned wheels."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import time
import zipfile
from pathlib import Path, PurePosixPath
from site import getsitepackages
from typing import IO

from crewplane.architecture.safe_file_paths import path_is_absent
from crewplane.architecture.safe_file_reads import read_contained_bytes
from crewplane.architecture.safe_files import contained_directory
from crewplane.artifacts.memory.asset_acquisition import verify_file
from crewplane.artifacts.memory.asset_profile import RuntimeLock

GENERATED_METADATA = {
    "RECORD",
    "INSTALLER",
    "REQUESTED",
    "direct_url.json",
    "uv_cache.json",
}


_MAX_INTERPRETER_BYTES = 128 * 1024**2
_MAX_RUNTIME_CONFIG_BYTES = 16 * 1024
_MAX_WHEEL_BYTES = 512 * 1024**2
_MAX_UNPACKED_WHEEL_BYTES = 1024**3
_MAX_WHEEL_MEMBER_BYTES = 512 * 1024**2
_MAX_INSTALLED_FILE_BYTES = 512 * 1024**2
_HASH_CHUNK_BYTES = 1024 * 1024


def trusted_base_python() -> Path:
    """Resolve the base executable, falling back to the running executable."""
    return Path(getattr(sys, "_base_executable", sys.executable)).resolve()


def verify_managed_runtime(
    generation: Path, runtime: RuntimeLock, deadline: float | None = None
) -> Path:
    """Validate a managed runtime without writing to its generation.

    Return the managed interpreter path. When supplied, `deadline` is an
    absolute monotonic timestamp.
    """
    root = generation / "runtime"
    interpreter, trusted_python = _verify_interpreter(root, runtime, deadline)
    _verify_runtime_config(root, trusted_python, deadline)
    site = _verified_site_packages(root, runtime)
    expected, metadata_dirs = _expected_package_files(generation, runtime, deadline)
    _verify_installed_package_files(site, expected, metadata_dirs, deadline)
    return interpreter


def _verify_interpreter(
    root: Path, runtime: RuntimeLock, deadline: float | None
) -> tuple[Path, Path]:
    interpreter = root / "bin" / "python"
    for name in ("python._pth", "pyvenv.cfg"):
        if not path_is_absent(interpreter.with_name(name)):
            raise ValueError(
                f"Unexpected managed interpreter path configuration: {name}"
            )
    trusted_python = trusted_base_python()
    expected_binary = _digest(
        read_contained_bytes(
            trusted_python.parent, trusted_python.name, _MAX_INTERPRETER_BYTES, deadline
        ),
        deadline,
    )
    for name in ("python", "python3", f"python{runtime.python_version}"):
        payload = read_contained_bytes(
            root, f"bin/{name}", _MAX_INTERPRETER_BYTES, deadline
        )
        if _digest(payload, deadline) != expected_binary:
            raise ValueError(
                "Managed interpreter differs from the current trusted Python."
            )
    if not os.access(interpreter, os.X_OK):
        raise ValueError("Managed interpreter is not executable.")
    return interpreter, trusted_python


def _verify_runtime_config(
    root: Path, trusted_python: Path, deadline: float | None
) -> None:
    config = read_contained_bytes(
        root, "pyvenv.cfg", _MAX_RUNTIME_CONFIG_BYTES, deadline
    ).decode()
    values: dict[str, str] = {}
    for line in io.StringIO(config, newline=None):
        key, separator, value = line.partition("=")
        key = key.strip().lower()
        if not separator or key not in {"home", "include-system-site-packages"}:
            continue
        if key in values:
            raise ValueError(f"Duplicate managed runtime setting: {key}.")
        values[key] = value.strip()
    if values.get("include-system-site-packages", "").lower() != "false":
        raise ValueError("Managed runtime exposes untrusted system packages.")
    if values.get("home") != str(trusted_python.parent):
        raise ValueError(
            "Managed runtime Python home differs from the trusted interpreter."
        )


def _verified_site_packages(root: Path, runtime: RuntimeLock) -> Path:
    python_library = f"python{runtime.python_version}"
    site = contained_directory(root, f"lib/{python_library}/site-packages")
    if site is None:
        raise ValueError("Managed runtime is missing its package directory.")
    for package_path in getsitepackages([str(root)]):
        candidate = Path(package_path)
        if not path_is_absent(candidate) and not candidate.samefile(site):
            raise ValueError(
                f"Managed runtime has an unverified package directory: {candidate}"
            )
    for entry in (root / "lib").iterdir():
        if entry.name != python_library:
            raise ValueError(f"Unlisted managed runtime library entry: {entry.name}")
    return site


def _expected_package_files(
    generation: Path, runtime: RuntimeLock, deadline: float | None
) -> tuple[dict[str, bytes], set[str]]:
    expected: dict[str, bytes] = {}
    metadata_dirs: set[str] = set()
    for package in runtime.packages:
        verify_file(generation, package, deadline)
        payload = read_contained_bytes(
            generation, package.path, _MAX_WHEEL_BYTES, deadline
        )
        if _digest(payload, deadline).hex() != package.sha256:
            raise ValueError("Pinned wheel changed before inspection.")
        with zipfile.ZipFile(io.BytesIO(payload)) as wheel:
            _record_wheel_inventory(wheel, expected, metadata_dirs, deadline)
    return expected, metadata_dirs


def _record_wheel_inventory(
    wheel: zipfile.ZipFile,
    expected: dict[str, bytes],
    metadata_dirs: set[str],
    deadline: float | None,
) -> None:
    if sum(member.file_size for member in wheel.infolist()) > _MAX_UNPACKED_WHEEL_BYTES:
        raise ValueError("Pinned wheel exceeds the bounded unpacked size.")
    for member in wheel.infolist():
        _check_deadline(deadline)
        if member.is_dir():
            continue
        member_path = _validated_wheel_member_path(member.filename)
        if member_path.parts[0].endswith(".dist-info"):
            metadata_dirs.add(member_path.parts[0])
            if member_path.name == "RECORD":
                continue
        if member.filename in expected:
            raise ValueError("Runtime wheels overwrite the same installed file.")
        if member.file_size > _MAX_WHEEL_MEMBER_BYTES:
            raise ValueError("Pinned wheel member exceeds its bounded size.")
        with wheel.open(member) as content:
            expected[member.filename] = _digest_wheel_member(content, deadline)


def _validated_wheel_member_path(filename: str) -> PurePosixPath:
    member_path = PurePosixPath(filename)
    if (
        member_path.is_absolute()
        or ".." in member_path.parts
        or "\\" in filename
        or str(member_path) != filename
    ):
        raise ValueError("Pinned wheel contains an unsafe member.")
    if any(part.endswith(".data") for part in member_path.parts):
        raise ValueError("Runtime wheel requires unsupported relocated data.")
    return member_path


def _digest_wheel_member(content: IO[bytes], deadline: float | None) -> bytes:
    digest = hashlib.sha256()
    while chunk := content.read(_HASH_CHUNK_BYTES):
        _check_deadline(deadline)
        digest.update(chunk)
    return digest.digest()


def _verify_installed_package_files(
    site: Path,
    expected: dict[str, bytes],
    metadata_dirs: set[str],
    deadline: float | None,
) -> None:
    observed = set()
    for path in site.rglob("*"):
        _check_deadline(deadline)
        if path.is_symlink():
            raise ValueError("Managed package tree contains a symlink.")
        if path.is_dir():
            continue
        relative = path.relative_to(site).as_posix()
        payload = read_contained_bytes(
            site, relative, _MAX_INSTALLED_FILE_BYTES, deadline
        )
        if relative in expected:
            if _digest(payload, deadline) != expected[relative]:
                raise ValueError(f"Managed runtime package bytes changed: {relative}")
            observed.add(relative)
        elif (
            len(path.relative_to(site).parts) != 2
            or path.parent.name not in metadata_dirs
            or path.name not in GENERATED_METADATA
        ):
            raise ValueError(f"Unlisted managed runtime code: {relative}")
        elif path.suffix == ".json" and not isinstance(json.loads(payload), dict):
            raise ValueError(f"Invalid generated installation metadata: {relative}")
    if observed != set(expected):
        raise ValueError("Managed runtime is missing pinned package files.")


def _digest(payload: bytes, deadline: float | None) -> bytes:
    digest = hashlib.sha256()
    view = memoryview(payload)
    for offset in range(0, len(view), _HASH_CHUNK_BYTES):
        _check_deadline(deadline)
        digest.update(view[offset : offset + _HASH_CHUNK_BYTES])
    _check_deadline(deadline)
    return digest.digest()


def _check_deadline(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("Managed runtime verification deadline expired.")

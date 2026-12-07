"""Memory-owned immutable generations and passive installation inspection."""

from __future__ import annotations

import os
import re
import shutil
import uuid
import zipfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir
from typing import Literal

from pydantic import Field

from crewplane.architecture.safe_file_reads import (
    open_regular_file,
    read_contained_bytes,
)
from crewplane.artifacts.atomic import atomic_write_json, atomic_write_text
from crewplane.artifacts.atomic_posix import sync_directory
from crewplane.artifacts.memory.asset_profile import (
    ReleaseProfile,
    RuntimeLock,
    resolve_release_profile,
)
from crewplane.artifacts.memory.io import (
    complete_memory_io,
    copy_memory_assets,
    remaining_setup_time,
)
from crewplane.artifacts.memory.locking import memory_lock
from crewplane.artifacts.memory.runtime_integrity import (
    trusted_base_python,
    verify_managed_runtime,
)
from crewplane.artifacts.memory.scoring_assets import (
    PreparedAssets,
    copy_prepared_assets,
    prepare_assets,
)
from crewplane.core.memory.models import Digest, FrozenModel, digest_payload
from crewplane.core.memory.policy import remaining_compilation_time
from crewplane.core.workspace.cache import paths_overlap, workspace_cache_root


class InstallationReceipt(FrozenModel):
    schema_version: Literal[1] = 1
    profile_digest: Digest
    generation: str = Field(pattern=r"^[a-f0-9]{32}$")
    runtime: RuntimeLock
    checks: tuple[Literal["bytes", "runtime", "graphs", "inference"], ...]


def installation_directory(profile: ReleaseProfile, cache_root: Path) -> Path:
    """Bind verified generations to both the installed scorer and its base Python."""
    return cache_root / digest_payload(
        (profile.digest, _crewplane_version(), str(trusted_base_python()))
    )


def installation_receipt_name(runtime: RuntimeLock) -> str:
    return f"ready-{digest_payload(runtime.model_dump(mode='json'))}.json"


@dataclass(frozen=True)
class InstallationStatus:
    state: Literal["ready", "missing", "corrupt", "incompatible"]
    detail: str
    prepared: PreparedAssets | None = None
    interpreter: Path | None = None
    generation: Path | None = None


def resolve_cache_root(project_root: Path) -> Path:
    root = workspace_cache_root(None) / "memory"
    if not root.is_absolute():
        raise ValueError("Memory cache root must be absolute.")
    _validate_root(root)
    if paths_overlap(root, project_root):
        raise ValueError(
            "Memory cache must be outside the project and its parent roots."
        )
    return root


def _validate_root(root: Path) -> None:
    if os.name == "nt":
        raise ValueError("Memory init requires supported Linux, macOS or WSL locking.")
    for path in (root, *root.parents):
        if path.is_symlink():
            raise ValueError(f"Memory cache path contains a symlink: {path}")
        if path.exists() and not path.is_dir():
            raise ValueError(f"Memory cache path is not a directory: {path}")


def inspect_installation(
    profile: ReleaseProfile,
    cache_root: Path,
    deadline: float | None = None,
    verify_contents: bool = True,
) -> InstallationStatus:
    """Read no optional modules and change nothing, including on corrupt receipts."""
    try:
        runtime = profile.runtime_for_current_platform()
    except ValueError as error:
        return InstallationStatus(
            "incompatible",
            f"{error} Run crewplane memory init with a supported installation.",
        )
    try:
        profile_root = installation_directory(profile, cache_root)
        _validate_root(profile_root)
        with open_regular_file(profile_root / "installer.lock"):
            receipt = InstallationReceipt.model_validate_json(
                read_contained_bytes(
                    profile_root,
                    installation_receipt_name(runtime),
                    1024 * 1024,
                    deadline,
                )
            )
        if (
            receipt.profile_digest != profile.digest
            or receipt.runtime != runtime
            or set(receipt.checks) != {"bytes", "runtime", "graphs", "inference"}
        ):
            raise ValueError(
                "Installation receipt does not bind the complete trusted profile verification."
            )
        generation = profile_root / "generations" / receipt.generation
        _validate_root(generation)
        interpreter = verify_managed_runtime(generation, runtime, deadline)
        prepared = prepare_assets(
            generation / "manifest.json", deadline, verify_contents
        )
        if prepared.manifest != profile.manifest:
            raise ValueError(
                "Installed manifest differs from the trusted release profile."
            )
        return InstallationStatus(
            "ready",
            "Verified managed runtime and numerical assets.",
            replace(prepared, interpreter=interpreter),
            interpreter,
            generation,
        )
    except TimeoutError:
        raise
    except FileNotFoundError as error:
        return InstallationStatus(
            "missing",
            f"Missing memory component: {error.filename}; run crewplane memory init.",
        )
    except (ValueError, OSError, zipfile.BadZipFile) as error:
        return InstallationStatus(
            "corrupt", f"{error}; run crewplane memory init to repair."
        )


def _crewplane_version() -> str:
    from importlib.metadata import version

    return version("crewplane")


@asynccontextmanager
async def use_prepared_assets(
    project_root: Path, deadline: float
) -> AsyncIterator[PreparedAssets]:
    """Keep the verified generation available until both scoring phases finish."""
    remaining_compilation_time(deadline)
    profile = await complete_memory_io(resolve_release_profile)
    try:
        cache = resolve_cache_root(project_root)
        profile_root = installation_directory(profile, cache)
        _validate_root(profile_root)
    except (ValueError, OSError) as error:
        raise ValueError(
            f"{error} Run crewplane memory init after correcting the cache location."
        ) from error
    lock = profile_root / "installer.lock"
    inspect = partial(
        inspect_installation, profile, cache, deadline, verify_contents=False
    )
    if not lock.exists(follow_symlinks=False):
        status = await complete_memory_io(inspect)
        if status.prepared is None:
            raise ValueError(status.detail)
    async with memory_lock(
        lock, exclusive=False, timeout_seconds=remaining_compilation_time(deadline)
    ):
        status = await complete_memory_io(inspect)
        remaining_compilation_time(deadline)
        if status.prepared is None:
            raise ValueError(status.detail)
        with TemporaryDirectory(
            prefix="crewplane-memory-assets-", dir=Path(gettempdir()).resolve()
        ) as directory:
            snapshot = Path(directory) / "assets"
            await copy_memory_assets(
                partial(copy_prepared_assets, status.prepared, snapshot, deadline)
            )
            yield replace(status.prepared, root=snapshot)


@asynccontextmanager
async def installation_transaction(
    profile: ReleaseProfile,
    cache_root: Path,
    timeout_seconds: float = 10.0,
    deadline: float | None = None,
) -> AsyncIterator[Path]:
    """Serialize writers for this installation and keep its virtualenv at a stable path."""
    remaining_setup_time(deadline)
    _validate_root(cache_root)
    runtime = profile.runtime_for_current_platform()
    cache_root.mkdir(parents=True, exist_ok=True)
    profile_root = installation_directory(profile, cache_root)
    _validate_root(profile_root)
    profile_root.mkdir(exist_ok=True)
    try:
        descriptor = os.open(
            profile_root / "installer.lock", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
        )
    except FileExistsError:
        pass
    else:
        os.close(descriptor)
    timeout_seconds = min(timeout_seconds, remaining_setup_time(deadline))
    async with memory_lock(
        profile_root / "installer.lock", timeout_seconds=timeout_seconds
    ):
        _recover_pending_generation(profile_root, profile)
        existing = shutil.disk_usage(cache_root)
        if (
            inspect_installation(profile, cache_root, deadline=deadline).state
            != "ready"
            and existing.free < profile.disk_requirement
        ):
            raise OSError(
                "Insufficient disk space for a verified memory installation and retained profile."
            )
        generations = profile_root / "generations"
        _validate_root(generations)
        generations.mkdir(exist_ok=True)
        generation = generations / uuid.uuid4().hex
        if generation.exists(follow_symlinks=False):
            raise FileExistsError(
                f"Installation generation already exists: {generation}"
            )
        marker = profile_root / "pending-generation"
        draft = InstallationReceipt(
            profile_digest=profile.digest,
            generation=generation.name,
            runtime=runtime,
            checks=(),
        )
        atomic_write_text(marker, draft.model_dump_json(), ensure_parent=False)
        try:
            generation.mkdir(mode=0o700)
        except OSError:
            marker.unlink()
            raise
        try:
            yield generation
        finally:
            _recover_pending_generation(profile_root, profile)


def _recover_pending_generation(profile_root: Path, profile: ReleaseProfile) -> None:
    marker = profile_root / "pending-generation"
    try:
        pending = read_contained_bytes(profile_root, marker.name, 1024 * 1024)
    except FileNotFoundError:
        return
    try:
        draft = InstallationReceipt.model_validate_json(pending)
    except ValueError as exc:
        raise ValueError("Invalid pending memory installation generation.") from exc
    if draft.profile_digest != profile.digest or draft.runtime not in profile.runtimes:
        raise ValueError("Pending memory installation belongs to a different profile.")
    name = draft.generation
    generation = profile_root / "generations" / name
    _validate_root(generation)
    if generation.exists() and not any(
        _may_be_published(profile_root / installation_receipt_name(runtime), name)
        for runtime in profile.runtimes
    ):
        shutil.rmtree(generation)
    marker.unlink()


def _may_be_published(receipt_path: Path, name: str) -> bool:
    try:
        receipt = InstallationReceipt.model_validate_json(
            read_contained_bytes(receipt_path.parent, receipt_path.name, 1024 * 1024)
        )
    except (OSError, ValueError):
        return False
    return receipt.generation == name


def _unused_generations(profile: ReleaseProfile, root: Path) -> set[Path]:
    generations = root / "generations"
    _validate_root(generations)
    unused = {
        path
        for path in generations.iterdir()
        if re.fullmatch(r"[a-f0-9]{32}", path.name)
        and path.is_dir(follow_symlinks=False)
    }
    if len(unused) < 2:
        return set()
    current = installation_receipt_name(profile.runtime_for_current_platform())
    receipts = [installation_receipt_name(runtime) for runtime in profile.runtimes]
    for name in (*receipts, "pending-generation"):
        try:
            receipt = InstallationReceipt.model_validate_json(
                read_contained_bytes(root, name, 1024 * 1024)
            )
        except FileNotFoundError:
            if name == current:
                return set()
            continue
        except ValueError:
            # A malformed receipt may still refer to any of these generations.
            return set()
        unused.discard(generations / receipt.generation)
    return unused


async def reclaim_unused_generations(
    profile: ReleaseProfile, cache: Path, deadline: float
) -> None:
    """Recheck receipts under the installer lock before removing old generations."""
    root = installation_directory(profile, cache)
    if not _unused_generations(profile, root):
        return
    async with memory_lock(
        root / "installer.lock", timeout_seconds=remaining_setup_time(deadline)
    ):
        unused = _unused_generations(profile, root)
        # A previous init may have stopped between replacing and syncing its receipt.
        sync_directory(root)
        for generation in unused:
            shutil.rmtree(generation)


def publish_installation(
    profile: ReleaseProfile,
    cache_root: Path,
    generation: Path,
    runtime: RuntimeLock,
    deadline: float | None = None,
) -> None:
    """Publish only after the caller completed supervised graph and inference checks."""
    expected = installation_directory(profile, cache_root) / "generations"
    if generation.parent != expected or not re.fullmatch(
        r"[a-f0-9]{32}", generation.name
    ):
        raise ValueError("Publication generation is outside the owned profile.")
    if runtime != profile.runtime_for_current_platform():
        raise ValueError("Publication runtime is incompatible with this release.")
    marker = expected.parent / "pending-generation"
    draft = InstallationReceipt.model_validate_json(
        read_contained_bytes(expected.parent, marker.name, 1024 * 1024, deadline)
    )
    if (
        draft.generation != generation.name
        or draft.runtime != runtime
        or draft.profile_digest != profile.digest
    ):
        raise ValueError("Publication does not match the pending memory installation.")
    verify_managed_runtime(generation, runtime, deadline)
    prepared = prepare_assets(generation / "manifest.json", deadline)
    if prepared.manifest != profile.manifest:
        raise ValueError(
            "Publication numerical manifest differs from the release profile."
        )
    receipt = draft.model_copy(
        update={"checks": ("bytes", "runtime", "graphs", "inference")}
    )
    atomic_write_json(marker, receipt.model_dump(mode="json"), ensure_parent=False)
    # Renaming the marker publishes the receipt and ends staging in the same operation.
    receipt_path = expected.parent / installation_receipt_name(runtime)
    remaining_setup_time(deadline)
    marker.replace(receipt_path)
    sync_directory(expected.parent)

import asyncio
import json
import os
import platform
import shutil
import sys
import time
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from crewplane.artifacts.memory import asset_installation
from crewplane.artifacts.memory.asset_acquisition import acquire_bundle
from crewplane.artifacts.memory.asset_installation import (
    inspect_installation,
    installation_directory,
    installation_receipt_name,
    installation_transaction,
    publish_installation,
    reclaim_unused_generations,
    resolve_cache_root,
)
from crewplane.artifacts.memory.runtime_integrity import verify_managed_runtime
from tests.helpers.memory_asset_profile import (
    install_fixture_runtime,
    write_release_bundle,
)
from tests.helpers.platforms import requires_project_memory

pytestmark = requires_project_memory


async def install_generation(profile, cache, source):
    runtime = profile.runtime_for_current_platform()
    async with installation_transaction(profile, cache) as generation:
        acquire_bundle(profile, runtime, generation, source)
        install_fixture_runtime(generation, runtime)
        publish_installation(profile, cache, generation, runtime)
    return generation


@pytest.fixture
def installed(tmp_path):
    source, cache = tmp_path / "source", tmp_path / "cache"
    profile = write_release_bundle(source, matching_interpreter=True)
    asyncio.run(install_generation(profile, cache, source))
    return profile, cache


def test_inspection_rehashes_and_is_passive(installed):
    profile, cache = installed
    before = {str(p): p.stat().st_mtime_ns for p in cache.rglob("*")}
    status = inspect_installation(profile, cache)
    assert status.state == "ready", status.detail
    assert status.prepared.interpreter == status.interpreter
    assert before == {str(p): p.stat().st_mtime_ns for p in cache.rglob("*")}
    target = status.generation / "encoder/model.onnx_data"
    metadata = target.stat()
    target.write_bytes(b"evil")
    os.utime(target, ns=(metadata.st_atime_ns, metadata.st_mtime_ns))
    assert inspect_installation(profile, cache).state == "corrupt"


@pytest.mark.parametrize("corrupt", [False, True])
def test_lookup_hashes_model_data_once_while_making_the_private_copy(
    installed, tmp_path, monkeypatch, corrupt
):
    profile, cache = installed
    monkeypatch.setattr(asset_installation, "resolve_release_profile", lambda: profile)
    monkeypatch.setattr(
        asset_installation, "resolve_cache_root", Mock(return_value=cache)
    )
    generation = inspect_installation(profile, cache).generation
    assert generation is not None
    target = generation / "encoder/model.onnx_data"
    original = target.read_bytes()
    if corrupt:
        target.write_bytes(bytes([original[0] ^ 1]) + original[1:])
    inode = target.stat().st_ino
    transferred = 0
    read = os.read

    def count_model_bytes(descriptor, count):
        nonlocal transferred
        data = read(descriptor, count)
        if data and os.fstat(descriptor).st_ino == inode:
            transferred += len(data)
        return data

    monkeypatch.setattr(os, "read", count_model_bytes)

    async def lookup():
        async with asset_installation.use_prepared_assets(
            tmp_path / "project", time.monotonic() + 30
        ) as assets:
            assert assets.root != generation
            assert (assets.root / "encoder/model.onnx_data").read_bytes() == original

    if corrupt:
        with pytest.raises(ValueError, match="asset digest mismatch"):
            asyncio.run(lookup())
    else:
        asyncio.run(lookup())
    assert transferred == len(original)


def test_ready_generations_coexist_for_each_runtime_in_one_profile(tmp_path):
    source, cache = tmp_path / "source", tmp_path / "cache"
    profile = write_release_bundle(source, matching_interpreter=True)
    first = profile.runtime_for_current_platform()
    second = first.model_copy(update={"machine": "other-fixture-architecture"})
    profile = profile.model_copy(update={"runtimes": (first, second)})

    generations = {}
    for runtime in profile.runtimes:
        if generations:
            root = installation_directory(profile, cache)
            published = root / installation_receipt_name(first)
            (root / "pending-generation").write_bytes(published.read_bytes())
        with patch.object(platform, "machine", return_value=runtime.machine):
            assert inspect_installation(profile, cache).state == "missing"
            generations[runtime.machine] = asyncio.run(
                install_generation(profile, cache, source)
            )
    for runtime in profile.runtimes:
        with patch.object(platform, "machine", return_value=runtime.machine):
            status = inspect_installation(profile, cache)
            assert status.state == "ready", status.detail
            assert status.generation == generations[runtime.machine]

    obsolete = generations[first.machine]
    replacement = asyncio.run(install_generation(profile, cache, source))
    asyncio.run(reclaim_unused_generations(profile, cache, time.monotonic() + 30))
    assert set(obsolete.parent.iterdir()) == {replacement, generations[second.machine]}


def test_new_client_release_requires_its_own_verified_installation(installed):
    profile, cache = installed
    with patch(
        "importlib.metadata.version",
        return_value="another-release",
    ):
        assert inspect_installation(profile, cache).state == "missing"
    assert inspect_installation(profile, cache).state == "ready"


def test_base_python_installations_share_a_cache_without_replacing_each_other(
    installed, tmp_path
):
    profile, cache = installed
    first = inspect_installation(profile, cache).generation
    assert first is not None
    with patch(
        "crewplane.artifacts.memory.asset_installation.trusted_base_python",
        return_value=tmp_path / "other-python/bin/python",
    ):
        assert inspect_installation(profile, cache).state == "missing"
        second = asyncio.run(install_generation(profile, cache, tmp_path / "source"))
        assert inspect_installation(profile, cache).generation == second
    assert first != second
    assert inspect_installation(profile, cache).generation == first


def test_verification_uses_the_base_python_when_a_project_launcher_differs(
    installed, tmp_path, monkeypatch
):
    import sys

    profile, cache = installed
    launcher = tmp_path / "project-python"
    launcher.write_bytes(b"older project launcher")
    monkeypatch.setattr(sys, "executable", str(launcher))
    status = inspect_installation(profile, cache)
    assert status.state == "ready", status.detail


def test_runtime_receipt_cannot_authorize_modified_code(installed):
    profile, cache = installed
    status = inspect_installation(profile, cache)
    target = (
        status.generation
        / "runtime/lib"
        / f"python{profile.runtimes[0].python_version}/site-packages/numpy/__init__.py"
    )
    target.write_bytes(b"raise RuntimeError('untrusted')\n")
    assert inspect_installation(profile, cache).state == "corrupt"


def test_runtime_uses_normalized_isolation_settings(installed):
    profile, cache = installed
    status = inspect_installation(profile, cache)
    path = status.generation / "runtime/pyvenv.cfg"
    config = path.read_bytes().replace(
        b"include-system-site-packages = false", b"INCLUDE-SYSTEM-SITE-PACKAGES= False"
    )
    path.write_bytes(config)
    assert inspect_installation(profile, cache).state == "ready"
    for duplicate in (b"include-system-site-packages=false", b"HOME = other"):
        path.write_bytes(config + b"\n" + duplicate + b"\n")
        assert inspect_installation(profile, cache).state == "corrupt"


def test_runtime_requires_executable_interpreter(installed):
    profile, cache = installed
    interpreter = inspect_installation(profile, cache).interpreter
    interpreter.chmod(interpreter.stat().st_mode & ~0o111)
    assert inspect_installation(profile, cache).state == "corrupt"


@pytest.mark.parametrize("filename", ["python._pth", "pyvenv.cfg"])
def test_runtime_rejects_interpreter_path_configuration(installed, filename):
    profile, cache = installed
    interpreter = inspect_installation(profile, cache).interpreter
    sidecar = interpreter.with_name(filename)
    sidecar.touch()
    status = inspect_installation(profile, cache)
    assert status.state == "corrupt"
    assert sidecar.name in status.detail


def test_runtime_rejects_extra_code(installed):
    profile, cache = installed
    status = inspect_installation(profile, cache)
    site = (
        status.generation
        / "runtime/lib"
        / f"python{profile.runtimes[0].python_version}/site-packages"
    )
    (site / "startup.pth").write_bytes(b"import evil\n")
    with pytest.raises(ValueError, match="Unlisted"):
        verify_managed_runtime(status.generation, profile.runtimes[0])


def test_inspection_rejects_unlisted_runtime_library_entry(installed):
    profile, cache = installed
    generation = inspect_installation(profile, cache).generation
    (generation / "runtime/lib/unlisted.txt").write_bytes(b"unlisted")

    status = inspect_installation(profile, cache)
    assert status.state == "corrupt"
    assert "unlisted.txt" in status.detail


def test_runtime_checks_platform_package_directory(installed, monkeypatch):
    profile, cache = installed
    runtime = profile.runtime_for_current_platform()
    generation = inspect_installation(profile, cache).generation
    root = generation / "runtime"
    monkeypatch.setattr(sys, "platlibdir", "platform-lib")
    alternate = (
        root / "platform-lib" / f"python{runtime.python_version}" / "site-packages"
    )
    alternate.mkdir(parents=True)

    with pytest.raises(ValueError, match="unverified package directory"):
        verify_managed_runtime(generation, runtime)

    alternate.rmdir()
    alternate.symlink_to(
        root / "lib" / alternate.parent.name / alternate.name, target_is_directory=True
    )
    assert verify_managed_runtime(generation, runtime) == root / "bin/python"


def test_failed_repair_preserves_prior_generation(installed):
    profile, cache = installed
    original = inspect_installation(profile, cache).generation

    async def repair():
        async with installation_transaction(profile, cache) as generation:
            (generation / "partial").write_bytes(b"partial")
            assert inspect_installation(profile, cache).generation == original
            raise ValueError("failure before publication")

    with pytest.raises(ValueError, match="failure"):
        asyncio.run(repair())
    status = inspect_installation(profile, cache)
    assert status.state == "ready"
    assert status.generation == original
    assert list(original.parent.iterdir()) == [original]


def test_failed_repair_reclaims_staging_with_damaged_receipt(installed):
    profile, cache = installed
    original = inspect_installation(profile, cache).generation
    root = installation_directory(profile, cache)
    (root / installation_receipt_name(profile.runtimes[0])).write_bytes(b"{")

    async def attempt():
        async with installation_transaction(profile, cache) as generation:
            (generation / "partial").write_bytes(b"incomplete")
            raise OSError("acquisition interrupted")

    for attempt_number in (1, 2):
        with pytest.raises(OSError, match="acquisition interrupted"):
            asyncio.run(attempt())
        assert list(original.parent.iterdir()) == [original], (
            f"partial generation after attempt {attempt_number}"
        )
        assert not (root / "pending-generation").exists()


def test_publication_requires_the_current_staging_generation(installed):
    profile, cache = installed
    previous = inspect_installation(profile, cache).generation

    async def attempt():
        async with installation_transaction(profile, cache):
            with pytest.raises(ValueError, match="pending memory installation"):
                publish_installation(profile, cache, previous, profile.runtimes[0])

    asyncio.run(attempt())
    assert inspect_installation(profile, cache).generation == previous
    assert list(previous.parent.iterdir()) == [previous]


def test_missing_inspection_creates_nothing(tmp_path):
    profile = write_release_bundle(tmp_path / "source", matching_interpreter=True)
    cache = tmp_path / "absent"
    assert inspect_installation(profile, cache).state == "missing"
    assert not cache.exists()


def test_missing_prepared_assets_preserve_inspection_detail(tmp_path, monkeypatch):
    profile = write_release_bundle(tmp_path / "source", matching_interpreter=True)
    cache = tmp_path / "absent"
    monkeypatch.setattr(
        asset_installation, "resolve_release_profile", Mock(return_value=profile)
    )
    monkeypatch.setattr(
        asset_installation, "resolve_cache_root", Mock(return_value=cache)
    )
    expected = inspect_installation(profile, cache)

    async def recall():
        async with asset_installation.use_prepared_assets(
            tmp_path / "project", time.monotonic() + 30
        ):
            pytest.fail("Missing assets were accepted")

    with pytest.raises(ValueError) as error:
        asyncio.run(recall())
    assert str(error.value) == expected.detail
    assert not cache.exists()


def test_platform_cache_rejects_overlapping_and_symlink_roots(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(project, target_is_directory=True)
    for root, reason in ((project, "outside"), (alias, "symlink")):
        monkeypatch.setattr(
            "crewplane.artifacts.memory.asset_installation.workspace_cache_root",
            Mock(return_value=root),
        )
        with pytest.raises(ValueError, match=reason):
            resolve_cache_root(project)


@pytest.mark.parametrize("marker_type", ["outside-path", "bare-name"])
def test_pending_generation_without_receipt_cannot_authorize_cleanup(
    installed, marker_type
):
    profile, cache = installed
    root = installation_directory(profile, cache)
    if marker_type == "bare-name":
        target = root / "generations" / ("a" * 32)
        pending = target.name.encode("ascii")
    else:
        target = cache / "outside"
        pending = b"../../outside"
    target.mkdir()
    marker = root / "pending-generation"
    marker.write_bytes(pending)

    async def retry():
        async with installation_transaction(profile, cache):
            pytest.fail("Unsafe pending generation was accepted")

    with pytest.raises(ValueError, match="Invalid pending"):
        asyncio.run(retry())
    assert target.is_dir()
    assert marker.read_bytes() == pending
    assert inspect_installation(profile, cache).state == "ready"


def test_pending_receipt_size_failure_is_not_reported_as_invalid_json(installed):
    profile, cache = installed
    root = installation_directory(profile, cache)
    marker = root / "pending-generation"
    pending = b" " * (1024 * 1024 + 1)
    marker.write_bytes(pending)
    generations = set((root / "generations").iterdir())

    async def retry():
        async with installation_transaction(profile, cache):
            pytest.fail("Oversized pending receipt was accepted")

    with pytest.raises(ValueError, match="1048576-byte read limit"):
        asyncio.run(retry())
    assert marker.read_bytes() == pending
    assert set((root / "generations").iterdir()) == generations


def test_spoofed_receipt_cannot_escape_generation(installed):
    profile, cache = installed
    receipt = installation_directory(profile, cache) / installation_receipt_name(
        profile.runtimes[0]
    )
    payload = json.loads(receipt.read_bytes())
    payload["generation"] = "../../outside"
    receipt.write_bytes(json.dumps(payload).encode())
    assert inspect_installation(profile, cache).state == "corrupt"


@pytest.mark.race
def test_installer_lock_serializes_writers_and_timeout(tmp_path):
    profile = write_release_bundle(tmp_path / "source", matching_interpreter=True)
    cache = tmp_path / "cache"

    async def scenario():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def first():
            async with installation_transaction(profile, cache):
                entered.set()
                await asyncio.wait_for(release.wait(), 5)

        task = asyncio.create_task(first())
        try:
            await asyncio.wait_for(entered.wait(), 5)
            with pytest.raises(TimeoutError, match="lock"):
                async with installation_transaction(
                    profile, cache, timeout_seconds=0.01
                ):
                    pytest.fail("second installer entered a held lock")
        finally:
            release.set()
            await asyncio.wait_for(task, 5)
        async with installation_transaction(profile, cache):
            pass

    asyncio.run(scenario())


def test_insufficient_space_does_not_publish(tmp_path, monkeypatch):
    from collections import namedtuple
    from unittest.mock import Mock

    profile = write_release_bundle(tmp_path / "source", matching_interpreter=True)
    cache = tmp_path / "cache"
    usage = namedtuple("usage", "total used free")(100, 99, 1)

    monkeypatch.setattr(
        "crewplane.artifacts.memory.asset_installation.shutil.disk_usage",
        Mock(return_value=usage),
    )

    async def install():
        async with installation_transaction(profile, cache):
            pytest.fail("entered without sufficient space")

    with pytest.raises(OSError, match="disk space"):
        asyncio.run(install())
    assert inspect_installation(profile, cache).state == "missing"


@pytest.mark.parametrize("failure", ["atomic_write_json", "sync_directory"])
def test_publication_failure_retains_the_visible_generation(
    installed, tmp_path, monkeypatch, failure
):
    from unittest.mock import Mock

    profile, cache = installed
    original = inspect_installation(profile, cache).generation
    monkeypatch.setattr(
        f"crewplane.artifacts.memory.asset_installation.{failure}",
        Mock(side_effect=OSError("publication denied")),
    )

    async def repair():
        async with installation_transaction(profile, cache) as generation:
            acquire_bundle(
                profile, profile.runtimes[0], generation, tmp_path / "source"
            )
            install_fixture_runtime(generation, profile.runtimes[0])
            publish_installation(profile, cache, generation, profile.runtimes[0])

    with pytest.raises(OSError, match="publication denied"):
        asyncio.run(repair())
    ready = inspect_installation(profile, cache).generation
    assert ready is not None
    assert (ready == original) == (failure == "atomic_write_json")
    assert set(original.parent.iterdir()) == {original, ready}


@pytest.mark.race
@pytest.mark.parametrize("receipt_state", ["missing", "corrupt"])
def test_process_crash_releases_installer_lock_without_publishing(
    tmp_path, receipt_state
):
    import subprocess
    import sys

    from tests.helpers.memory_processes import line
    from tests.helpers.processes import kill_process_group

    profile = write_release_bundle(tmp_path / "source", matching_interpreter=True)
    cache = tmp_path / "cache"
    root = installation_directory(profile, cache)
    if receipt_state == "corrupt":
        receipt = root / installation_receipt_name(profile.runtimes[0])
        receipt.parent.mkdir(parents=True)
        receipt.write_bytes(b"{")
    profile_path = tmp_path / "profile.json"
    profile_path.write_bytes(profile.model_dump_json().encode())
    worker = Path(__file__).parents[3] / "fixtures/memory/installation_worker.py"
    process = subprocess.Popen(
        [sys.executable, "-u", str(worker), str(profile_path), str(cache)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        bufsize=0,
    )
    try:
        assert line(process) == "attempting"
        assert line(process) == "locked"
        (partial,) = (root / "generations").glob("*/partial")
        lock = root / "installer.lock"
        inode = lock.stat().st_ino
        process.kill()
        process.wait(timeout=5)
        assert inspect_installation(profile, cache).state == receipt_state

        async def retry():
            async with installation_transaction(profile, cache, timeout_seconds=0.5):
                assert lock.stat().st_ino == inode

        usage = shutil.disk_usage(cache)

        def space_after_recovery(path):
            assert path == cache
            return usage._replace(free=0) if partial.exists() else usage

        with patch.object(shutil, "disk_usage", new=space_after_recovery):
            asyncio.run(retry())
        assert not partial.parent.exists()
    finally:
        kill_process_group(process.pid)
        process.communicate(timeout=5)

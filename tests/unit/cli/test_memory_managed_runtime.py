import asyncio
import json
import shutil
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from crewplane.architecture.contracts import CommandResult
from crewplane.artifacts.memory.asset_acquisition import acquire_bundle
from crewplane.artifacts.memory.runtime_integrity import verify_managed_runtime
from crewplane.artifacts.memory.scoring_assets import prepare_assets
from crewplane.cli.memory import managed_runtime
from crewplane.core.memory import policy
from crewplane.runtime.agent.invocation.command import run_command_once
from crewplane.runtime.agent.process.drain import (
    ProcessDrainError,
    ProcessDrainEvidence,
)
from tests.helpers.memory_asset_profile import write_release_bundle
from tests.helpers.platforms import requires_posix


@requires_posix
def test_standard_package_tool_installs_pinned_fixture_wheels_offline(tmp_path):
    source, generation = tmp_path / "source", tmp_path / "generation"
    generation.mkdir()
    profile = write_release_bundle(source, matching_interpreter=True)
    runtime = profile.runtime_for_current_platform()
    acquire_bundle(profile, runtime, generation, source)
    interpreter = asyncio.run(
        managed_runtime.provision_runtime(generation, runtime, time.monotonic() + 30)
    )
    assert interpreter == generation / "runtime/bin/python"
    assert verify_managed_runtime(generation, runtime) == interpreter
    assert not list((generation / "runtime").rglob("*.pyc"))


def test_scorer_loads_only_crewplane_from_the_client_installation(tmp_path):
    package = tmp_path / "client" / "crewplane"
    worker = package / "cli" / "memory"
    worker.mkdir(parents=True)
    (package / "__init__.py").write_bytes(b"from_client = True\n")
    (package.parent / "client_only_dependency.py").touch()
    (worker / "scorer.py").write_bytes(
        b"from importlib.util import find_spec\n"
        b"import crewplane\n"
        b"assert crewplane.from_client\n"
        b"assert find_spec('client_only_dependency') is None\n"
        b"print('isolated scorer started')\n"
    )
    entry = worker / "scorer_entry.py"
    shutil.copyfile(Path(managed_runtime.__file__).with_name(entry.name), entry)
    result = subprocess.run(
        # The synthetic client has no site packages. Isolate its imports from
        # coverage startup hooks and any actual installed client dependencies.
        [sys.executable, "-I", "-S", "-B", str(entry)],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.stdout.strip() == "isolated scorer started"


@requires_posix
def test_venv_creation_uses_the_resolved_base_interpreter(tmp_path, monkeypatch):
    profile = write_release_bundle(tmp_path / "source")
    base = Path(getattr(sys, "_base_executable", sys.executable)).resolve()
    alias = tmp_path / "python-bin"
    alias.symlink_to(base.parent, target_is_directory=True)
    monkeypatch.setattr(sys, "executable", str(alias / base.name))
    monkeypatch.setattr(sys, "_base_executable", str(alias / base.name))
    runner = AsyncMock(return_value=CommandResult(0, "", ""))
    monkeypatch.setattr(managed_runtime, "run_command_once", runner)
    asyncio.run(
        managed_runtime.provision_runtime(
            tmp_path / "generation", profile.runtimes[0], time.monotonic() + 30
        )
    )
    command = runner.await_args_list[0].args[0]
    assert command[:4] == [str(base), "-I", "-m", "venv"]


def test_missing_package_tool_fails_before_creating_runtime(tmp_path, monkeypatch):
    profile = write_release_bundle(tmp_path / "source")
    monkeypatch.setattr(managed_runtime.shutil, "which", Mock(return_value=None))
    monkeypatch.setattr(
        managed_runtime.importlib.util, "find_spec", Mock(return_value=None)
    )
    generation = tmp_path / "absent"
    with pytest.raises(ValueError, match="pip or uv"):
        asyncio.run(
            managed_runtime.provision_runtime(
                generation, profile.runtimes[0], time.monotonic() + 30
            )
        )
    assert not generation.exists()


def test_active_verification_uses_managed_interpreter_and_owned_environment(
    tmp_path, monkeypatch
):
    from crewplane.architecture.contracts import CommandResult

    profile = write_release_bundle(tmp_path / "source")
    assets = replace(
        prepare_assets(tmp_path / "source/manifest.json"),
        interpreter=tmp_path / "managed/bin/python",
    )
    monkeypatch.setattr(policy, "SCORING_MEMORY_BYTES", 64 * 1024**2)
    observed = []

    async def run(
        command, stdin, log, append, header, cwd, context, timeout, environment
    ):
        del stdin, log, append, header, context, timeout
        assert command[:5] == [
            str(assets.interpreter),
            "-I",
            "-B",
            str(Path(managed_runtime.__file__).with_name("scorer_entry.py")),
            str(policy.SCORING_MEMORY_BYTES),
        ]
        assert json.loads(Path(command[-2]).read_bytes())["operation"] == "verify"
        assert environment.set["UV_OFFLINE"] == "1"
        assert environment.set["PYTHONDONTWRITEBYTECODE"] == "1"
        observed.append(cwd)
        return CommandResult(
            0,
            json.dumps({"verified": ["runtime", "graphs", "encoder", "reranker"]}),
            "",
        )

    monkeypatch.setattr(managed_runtime, "run_command_once", run)
    asyncio.run(
        managed_runtime.verify_runtime(
            assets,
            profile,
            profile.runtimes[0],
            time.monotonic() + 30,
        )
    )
    assert observed and all(not path.exists() for path in observed)


def test_expired_setup_deadline_never_launches_process(tmp_path, monkeypatch):
    profile = write_release_bundle(tmp_path / "source")
    runner = AsyncMock()
    monkeypatch.setattr(managed_runtime, "run_command_once", runner)
    with pytest.raises(TimeoutError, match="deadline"):
        asyncio.run(
            managed_runtime.provision_runtime(
                tmp_path / "generation", profile.runtimes[0], 0
            )
        )
    runner.assert_not_awaited()


@pytest.mark.race
@pytest.mark.parametrize("failed_drain", [False, True])
def test_parent_runtime_timeout_retains_cancellation_and_drain_evidence(
    tmp_path, monkeypatch, failed_drain
):
    profile = write_release_bundle(tmp_path / "source")
    locations, cancellations = [], []
    drain_error = (
        ProcessDrainError(
            ProcessDrainEvidence(123, 123, True, False), "fixture drain failure"
        )
        if failed_drain
        else None
    )

    async def run(command, stdin, log, append, header, cwd, context, idle, environment):
        del command, stdin, log, append, header, context, idle, environment
        locations.append(cwd)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError as error:
            cancellations.append(error)
            assert cwd.exists()
            if drain_error is not None:
                error.add_note(str(drain_error))
                error.__cause__ = drain_error
            raise

    monkeypatch.setattr(managed_runtime, "run_command_once", run)
    with pytest.raises(
        TimeoutError, match="Memory managed runtime setup timed out"
    ) as failure:
        asyncio.run(
            managed_runtime.provision_runtime(
                tmp_path / "generation",
                profile.runtimes[0],
                time.monotonic() + 0.2,
            )
        )
    assert len(cancellations) == 1
    assert isinstance(failure.value.__cause__, TimeoutError)
    assert failure.value.__cause__.__cause__ is cancellations[0]
    assert cancellations[0].__cause__ is drain_error
    if drain_error is not None:
        assert cancellations[0].__notes__ == [str(drain_error)]
    assert locations and all(not path.exists() for path in locations)


@requires_posix
def test_missing_offline_wheel_fails_without_runtime_publication(tmp_path):
    source, generation = tmp_path / "source", tmp_path / "generation"
    generation.mkdir()
    profile = write_release_bundle(source)
    runtime = profile.runtimes[0]
    acquire_bundle(profile, runtime, generation, source)
    (generation / runtime.packages[0].path).unlink()
    with pytest.raises(ValueError, match="scorer failed"):
        asyncio.run(
            managed_runtime.provision_runtime(
                generation, runtime, time.monotonic() + 30
            )
        )
    assert not list(tmp_path.rglob("ready-*.json"))


@pytest.mark.race
@requires_posix
def test_runtime_setup_cancellation_drains_owned_process(tmp_path, monkeypatch):
    import os

    from crewplane.core.memory.scoring import DenseRequest
    from tests.helpers.hybrid_memory import IDENTITY

    fixture = Path(__file__).parents[2] / "fixtures/memory/scorer_worker.py"
    profile = write_release_bundle(tmp_path / "source")
    request = tmp_path / "request.json"
    request.write_bytes(
        json.dumps(
            {
                "request": DenseRequest(
                    identity=IDENTITY, windows=(), facets=()
                ).model_dump(mode="json")
            }
        ).encode()
    )
    locations = []

    async def run_fixture(
        command, stdin, log, append, header, cwd, context, timeout, environment
    ):
        del command
        locations.append(cwd)
        return await run_command_once(
            [sys.executable, str(fixture), "descendant-wait", str(request)],
            stdin,
            log,
            append,
            header,
            cwd,
            context,
            timeout,
            environment,
        )

    monkeypatch.setattr(managed_runtime, "run_command_once", run_fixture)

    async def scenario():
        task = asyncio.create_task(
            managed_runtime.provision_runtime(
                tmp_path / "generation",
                profile.runtimes[0],
                time.monotonic() + 30,
            )
        )
        try:
            async with asyncio.timeout(5):
                while not (tmp_path / "ready").exists():
                    await asyncio.sleep(0.01)
            pids = [
                int((tmp_path / name).read_text()) for name in ("ready", "descendant")
            ]
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 10)
            for pid in pids:
                with pytest.raises(ProcessLookupError):
                    os.kill(pid, 0)
        finally:
            if not task.done():
                task.cancel()
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 10)

    asyncio.run(scenario())
    assert locations and all(not location.exists() for location in locations)

"""The acquisition child shares the established process supervisor contract."""

import asyncio
import json
import os
import sys
import threading
import time
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from crewplane.architecture.contracts import CommandResult
from crewplane.artifacts.memory import asset_acquisition, scoring_assets
from crewplane.artifacts.memory.asset_acquisition import AcquisitionRequest
from crewplane.artifacts.memory.io import copy_memory_assets
from crewplane.artifacts.memory.scoring_assets import prepare_assets
from crewplane.cli.memory import acquisition
from crewplane.core.memory.scoring import DenseRequest
from crewplane.runtime.agent.invocation.command import run_command_once
from crewplane.runtime.agent.process.drain import (
    ProcessDrainError,
    ProcessDrainEvidence,
)
from tests.helpers.hybrid_memory import IDENTITY
from tests.helpers.memory_asset_profile import write_release_bundle
from tests.helpers.platforms import requires_posix


@pytest.mark.race
@pytest.mark.parametrize("phase", ["acquire", "score"])
@pytest.mark.parametrize("copy_fails", [False, True])
def test_cancelled_asset_copy_stops_reading_and_drains_its_worker(
    tmp_path, monkeypatch, phase, copy_fails
):
    bundle = tmp_path / "bundle"
    profile = write_release_bundle(bundle)
    entered, release = threading.Event(), threading.Event()
    failure = OSError("asset copy failed")
    chunks_read = 0

    if phase == "acquire":
        files = asset_acquisition
        operation = acquisition.acquire_assets(
            profile,
            profile.runtimes[0],
            tmp_path / "generation",
            bundle,
            time.monotonic() + 30,
        )
    else:
        files = scoring_assets
        assets = prepare_assets(bundle / "manifest.json")
        operation = copy_memory_assets(
            partial(
                scoring_assets.copy_prepared_assets,
                assets,
                tmp_path / "snapshot",
                time.monotonic() + 30,
            )
        )

    read_chunks = files.bounded_file_chunks

    def paused_read(descriptor):
        nonlocal chunks_read
        for chunk in read_chunks(descriptor):
            chunks_read += 1
            entered.set()
            if not release.wait(5):
                raise TimeoutError("Copy was never released")
            if copy_fails:
                raise failure
            yield chunk

    monkeypatch.setattr(files, "bounded_file_chunks", paused_read)

    async def scenario():
        task = asyncio.create_task(operation)
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            release.set()
            with pytest.raises(asyncio.CancelledError) as cancelled:
                await asyncio.wait_for(task, 5)
            if copy_fails:
                assert cancelled.value.__cause__ is failure
            assert chunks_read == 1
        finally:
            release.set()
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "clock_readings", [(1.0,), (0.0, 1.0)], ids=["before-request", "after-request"]
)
def test_expired_acquisition_deadline_never_launches_child(
    tmp_path, monkeypatch, clock_readings
):
    profile = write_release_bundle(tmp_path / "bundle")
    runner = AsyncMock()
    clock = SimpleNamespace(monotonic=iter(clock_readings).__next__)
    monkeypatch.setattr(acquisition, "time", clock)
    monkeypatch.setattr(acquisition, "run_command_once", runner)
    with pytest.raises(TimeoutError, match="deadline expired before asset acquisition"):
        asyncio.run(
            acquisition.acquire_assets(
                profile, profile.runtimes[0], tmp_path / "generation", None, 1.0
            )
        )
    runner.assert_not_awaited()


@pytest.mark.parametrize("result", ["success", "invalid", "failure", "timeout"])
def test_acquisition_binds_request_and_cleans_child_output(
    tmp_path, monkeypatch, result
):
    profile = write_release_bundle(tmp_path / "bundle")
    destination, locations = tmp_path / "generation", []
    deadline = time.monotonic() + 30
    captures = []

    async def run(command, stdin, log, append, header, cwd, context, idle, environment):
        del log, append, header, context
        assert command[:5] == [
            sys.executable,
            "-I",
            "-B",
            "-m",
            "crewplane.artifacts.memory.asset_acquisition",
        ]
        assert stdin is None and idle is None
        assert Path(command[-1]) == destination
        request = AcquisitionRequest.model_validate_json(Path(command[-2]).read_bytes())
        assert request.profile == profile and request.deadline == deadline
        assert environment.set["PYTHONDONTWRITEBYTECODE"] == "1"
        assert environment.set["HOME"] == str(cwd / "home")
        locations.append(cwd)
        stdout, stderr = cwd / "stdout", cwd / "stderr"
        stdout.write_bytes(
            json.dumps(
                {"acquired": profile.digest if result == "success" else "wrong"}
            ).encode()
        )
        stderr.write_bytes(b"pinned digest mismatch")
        captures.extend((stdout, stderr))
        return CommandResult(
            124 if result == "timeout" else 1 if result == "failure" else 0,
            "",
            "pinned digest mismatch",
            stdout_path=stdout,
            stderr_path=stderr,
        )

    monkeypatch.setattr(acquisition, "run_command_once", run)
    operation = acquisition.acquire_assets(
        profile, profile.runtimes[0], destination, None, deadline
    )
    if result == "success":
        asyncio.run(operation)
    else:
        expected, message = (
            (TimeoutError, "timed out")
            if result == "timeout"
            else (ValueError, "invalid receipt")
            if result == "invalid"
            else (ValueError, "asset acquisition failed")
        )
        with pytest.raises(expected, match=message):
            asyncio.run(operation)
    assert captures and all(not path.exists() for path in captures)
    assert locations and all(not path.exists() for path in locations)


@pytest.mark.race
@pytest.mark.parametrize("failed_drain", [False, True])
def test_parent_acquisition_timeout_retains_cancellation_and_drain_evidence(
    tmp_path, monkeypatch, failed_drain
):
    profile = write_release_bundle(tmp_path / "bundle")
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

    monkeypatch.setattr(acquisition, "run_command_once", run)
    with pytest.raises(
        TimeoutError, match="Memory asset acquisition timed out"
    ) as failure:
        asyncio.run(
            acquisition.acquire_assets(
                profile,
                profile.runtimes[0],
                tmp_path / "generation",
                None,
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


@pytest.mark.race
@requires_posix
def test_cancelled_acquisition_drains_child_and_descendants(tmp_path, monkeypatch):
    fixture = Path(__file__).parents[2] / "fixtures/memory/scorer_worker.py"
    profile = write_release_bundle(tmp_path / "bundle")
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
        command, stdin, log, append, header, cwd, context, idle, environment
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
            idle,
            environment,
        )

    monkeypatch.setattr(acquisition, "run_command_once", run_fixture)

    async def scenario():
        task = asyncio.create_task(
            acquisition.acquire_assets(
                profile,
                profile.runtimes[0],
                tmp_path / "generation",
                None,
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
                await asyncio.wait_for(task, 5)
            for pid in pids:
                with pytest.raises(ProcessLookupError):
                    os.kill(pid, 0)
        finally:
            if not task.done():
                task.cancel()
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)

    asyncio.run(scenario())
    assert locations and all(not path.exists() for path in locations)

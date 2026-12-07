import asyncio
import os
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError

from crewplane.architecture.contracts import CommandResult
from crewplane.artifacts.memory.scoring_assets import prepare_assets
from crewplane.cli.memory import scoring
from crewplane.core.memory import policy
from crewplane.core.memory.scoring import (
    DenseRequest,
    RerankPair,
    RerankRequest,
    ScoringText,
)
from crewplane.runtime.agent.invocation.command import run_command_once
from tests.helpers.memory_scoring_assets import (
    install_onnx_fixture,
    write_scoring_assets,
)
from tests.helpers.platforms import requires_posix, symlink_or_skip

FIXTURE = Path(__file__).parents[2] / "fixtures/memory/scorer_worker.py"


def fixture_runner(mode, locations, descendants=None):
    async def run(
        cmd,
        stdin_data,
        log_file,
        append_log,
        log_header,
        cwd,
        invocation_context,
        idle_timeout_seconds,
        child_environment,
    ):
        settings = child_environment.set
        assert settings["ORT_DISABLE_TELEMETRY"] == "1"
        for key, directory in (
            ("HOME", "home"),
            ("XDG_CONFIG_HOME", "config"),
            ("XDG_CACHE_HOME", "cache"),
            ("XDG_DATA_HOME", "data"),
        ):
            assert settings[key] == str(cwd / directory)
        for key in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
            assert settings[key] == "1"
        assert settings["TOKENIZERS_PARALLELISM"] == "false"
        assert not any(key.startswith("HF_") for key in settings)
        locations.append(cwd)
        result = await run_command_once(
            [sys.executable, str(FIXTURE), mode, cmd[-2]],
            stdin_data,
            log_file,
            append_log,
            log_header,
            cwd,
            invocation_context,
            idle_timeout_seconds,
            child_environment,
        )
        if descendants is not None:
            descendants.append(int((cwd / "descendant").read_text()))
        return result

    return run


def request_for(assets):
    return DenseRequest(
        identity=assets.identity,
        windows=(ScoringText(input_id="w", text="passage"),),
        facets=(ScoringText(input_id="f", text="query"),),
    )


@pytest.mark.parametrize("linked_temp", [False, True])
def test_dense_subprocess_binding_and_temporary_cleanup(
    tmp_path, monkeypatch, linked_temp
):
    if linked_temp:
        physical = tmp_path / "temp"
        physical.mkdir()
        alias = tmp_path / "temp-link"
        symlink_or_skip(alias, physical, target_is_directory=True)
        monkeypatch.setattr(tempfile, "tempdir", str(alias))
    assets = replace(
        prepare_assets(write_scoring_assets(tmp_path / "assets")),
        interpreter=Path(sys.executable),
    )
    locations = []
    monkeypatch.setattr(policy, "SCORING_MEMORY_BYTES", 64 * 1024**2)
    with patch.object(
        scoring, "run_command_once", wraps=fixture_runner("valid", locations)
    ) as launch:
        for attempt in range(2):
            result = asyncio.run(scoring.score_dense(request_for(assets), assets, 30))
            assert result.rankings[0].candidates[0].window_id == "w"
            assert len(locations) == attempt + 1
            assert launch.await_args.args[0][-3] == str(policy.SCORING_MEMORY_BYTES)
    assert len(locations) == 2 and all(not path.exists() for path in locations)
    assert all(path == path.resolve() for path in locations)


@pytest.mark.parametrize("mode", ["malformed", "nan", "mismatch", "nonzero"])
def test_subprocess_failures_do_not_leave_temporary_state(tmp_path, mode):
    assets = replace(
        prepare_assets(write_scoring_assets(tmp_path / "assets")),
        interpreter=Path(sys.executable),
    )
    locations = []
    with (
        patch.object(scoring, "run_command_once", new=fixture_runner(mode, locations)),
        pytest.raises((ValueError, ValidationError)),
    ):
        asyncio.run(scoring.score_dense(request_for(assets), assets, 30))
    assert all(not path.exists() for path in locations)


def test_expired_deadline_never_starts_process(tmp_path):
    assets = replace(
        prepare_assets(write_scoring_assets(tmp_path / "assets")),
        interpreter=Path(sys.executable),
    )
    with (
        patch.object(scoring, "run_command_once") as runner,
        pytest.raises(ValueError, match="deadline expired"),
    ):
        asyncio.run(scoring.score_dense(request_for(assets), assets, 0))
    runner.assert_not_called()


@pytest.mark.race
@requires_posix
@pytest.mark.parametrize("mode", ["wait", "descendant-wait"])
def test_cancellation_drains_fixture_before_temporary_cleanup(tmp_path, mode):
    assets = replace(
        prepare_assets(write_scoring_assets(tmp_path / "assets")),
        interpreter=Path(sys.executable),
    )
    locations = []

    async def exercise():
        task = asyncio.create_task(scoring.score_dense(request_for(assets), assets, 30))
        try:
            async with asyncio.timeout(10):
                while not locations or not (locations[0] / "ready").exists():
                    await asyncio.sleep(0.01)
            pids = [int((locations[0] / "ready").read_text())]
            if mode == "descendant-wait":
                pids.append(int((locations[0] / "descendant").read_text()))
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

    with patch.object(scoring, "run_command_once", new=fixture_runner(mode, locations)):
        asyncio.run(exercise())
    assert not locations[0].exists()


def test_output_size_and_unconfirmed_capture_cleanup_are_fatal(tmp_path, monkeypatch):
    assets = replace(
        prepare_assets(write_scoring_assets(tmp_path / "assets")),
        interpreter=Path(sys.executable),
    )
    monkeypatch.setattr(policy, "SCORING_MEMORY_BYTES", 50000)
    with (
        patch.object(
            scoring,
            "run_command_once",
            AsyncMock(return_value=CommandResult(0, "x" * 13000, "")),
        ),
        pytest.raises(ValueError, match="bounded"),
    ):
        asyncio.run(scoring.score_dense(request_for(assets), assets, 30))
    capture = tmp_path / "capture"
    capture.mkdir()
    with (
        patch.object(
            scoring,
            "run_command_once",
            AsyncMock(return_value=CommandResult(7, "", "", stdout_path=capture)),
        ),
        pytest.raises(RuntimeError, match="cleanup"),
    ):
        asyncio.run(scoring.score_dense(request_for(assets), assets, 30))


def test_worker_timeout_is_explicit_and_cleans_temporary_state(tmp_path):
    assets = replace(
        prepare_assets(write_scoring_assets(tmp_path / "assets")),
        interpreter=Path(sys.executable),
    )
    locations = []
    with (
        patch.object(
            scoring, "run_command_once", new=fixture_runner("wait", locations)
        ),
        pytest.raises(TimeoutError),
    ):
        asyncio.run(scoring.score_dense(request_for(assets), assets, 0.25))
    assert locations and all(not path.exists() for path in locations)


def test_rerank_uses_same_supervised_binding_and_cleanup(tmp_path):
    assets = replace(
        prepare_assets(write_scoring_assets(tmp_path / "assets")),
        interpreter=Path(sys.executable),
    )
    request = RerankRequest(
        identity=assets.identity,
        pairs=(
            RerankPair(
                pair_id="p",
                role_id="r",
                facet_id="f",
                window_id="w",
                query="question",
                passage="whole lesson conditions and evidence",
            ),
        ),
    )
    locations = []
    with patch.object(
        scoring, "run_command_once", new=fixture_runner("valid", locations)
    ):
        result = asyncio.run(scoring.score_rerank(request, assets, 30))
    assert result.scores[0].pair_id == "p"
    assert all(not path.exists() for path in locations)


@pytest.mark.race
@requires_posix
def test_completed_scorer_drains_descendant_before_temporary_cleanup(tmp_path):
    assets = replace(
        prepare_assets(write_scoring_assets(tmp_path / "assets")),
        interpreter=Path(sys.executable),
    )
    locations, descendants = [], []
    with patch.object(
        scoring,
        "run_command_once",
        new=fixture_runner("descendant-exit", locations, descendants),
    ):
        asyncio.run(scoring.score_dense(request_for(assets), assets, 30))
    assert len(descendants) == 1
    with pytest.raises(ProcessLookupError):
        os.kill(descendants[0], 0)
    assert all(not path.exists() for path in locations)


@pytest.fixture(autouse=True)
def onnx_boundary(monkeypatch):
    install_onnx_fixture(monkeypatch)


def test_unmanaged_assets_cannot_invoke_host_numerical_packages(tmp_path, monkeypatch):
    assets = prepare_assets(write_scoring_assets(tmp_path / "assets"))
    runner = AsyncMock()
    monkeypatch.setattr(scoring, "run_command_once", runner)
    with pytest.raises(ValueError, match="Managed memory interpreter"):
        asyncio.run(scoring.score_dense(request_for(assets), assets, 30))
    runner.assert_not_awaited()

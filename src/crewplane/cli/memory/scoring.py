"""Supervise the two local numerical phases without creating persistent state."""

from __future__ import annotations

import asyncio
import json
import math
import os
import time
from collections.abc import Iterable
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir

from crewplane.architecture.contracts import ChildProcessEnvironment, CommandResult
from crewplane.architecture.safe_file_reads import read_contained_bytes
from crewplane.artifacts.memory.scoring_assets import PreparedAssets
from crewplane.core.memory import policy
from crewplane.core.memory.scoring import (
    DenseRequest,
    DenseResult,
    RerankPair,
    RerankRequest,
    RerankResult,
)
from crewplane.runtime.agent.invocation.command import run_command_once


def _scoring_exchange_limit() -> int:
    return min(policy.SCORING_MEMORY_BYTES // 4, 256 * 1024**2)


def build_rerank_request(
    pairs: Iterable[RerankPair], assets: PreparedAssets, deadline: float
) -> RerankRequest:
    """Bound repeated passages before assembling the full scorer payload."""
    policy.remaining_compilation_time(deadline)
    # The empty envelope includes the array brackets. Only pair values and separators grow.
    empty_request = RerankRequest(identity=assets.identity, pairs=())
    remaining = _scoring_exchange_limit() - len(_request_json(empty_request, assets))
    bounded: list[RerankPair] = []
    for pair in policy.within_compilation_deadline(pairs, deadline):
        remaining -= len(json.dumps(pair.model_dump(mode="json"))) + (
            2 if bounded else 0
        )
        if remaining < 0:
            raise ValueError(
                "Memory scoring input exceeds its bounded working-memory allowance."
            )
        bounded.append(pair)
    return RerankRequest(identity=assets.identity, pairs=tuple(bounded))


async def score_dense(
    request: DenseRequest,
    prepared_assets: PreparedAssets,
    remaining_seconds: float,
) -> DenseResult:
    result = DenseResult.model_validate_json(
        await _score(request, prepared_assets, remaining_seconds)
    )
    result.validate_request(request)
    return result


async def score_rerank(
    request: RerankRequest,
    prepared_assets: PreparedAssets,
    remaining_seconds: float,
) -> RerankResult:
    result = RerankResult.model_validate_json(
        await _score(request, prepared_assets, remaining_seconds)
    )
    result.validate_request(request)
    return result


async def _score(
    request: DenseRequest | RerankRequest,
    assets: PreparedAssets,
    remaining_seconds: float,
) -> bytes:
    if assets.interpreter is None:
        raise ValueError(
            "Managed memory interpreter is missing; run crewplane memory init."
        )
    if request.identity != assets.identity:
        raise ValueError("Scoring request disagrees with prepared numerical assets.")
    if not math.isfinite(remaining_seconds) or remaining_seconds <= 0:
        raise ValueError("Memory scoring compilation deadline expired.")
    deadline = time.monotonic() + min(remaining_seconds, policy.SCORING_TIMEOUT_SECONDS)
    with memory_working_directory("crewplane-memory-score-") as directory:
        root = Path(directory)
        payload = _request_json(request, assets)
        if len(payload) > _scoring_exchange_limit():
            raise ValueError(
                "Memory scoring input exceeds its bounded working-memory allowance."
            )
        (root / "request.json").write_bytes(payload.encode())
        environment = scorer_environment(root)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                "Memory scoring deadline expired before numerical invocation."
            )
        async with asyncio.timeout(remaining):
            result = await run_command_once(
                [
                    str(assets.interpreter),
                    "-I",
                    "-B",
                    str(Path(__file__).with_name("scorer_entry.py")),
                    str(policy.SCORING_MEMORY_BYTES),
                    str(root / "request.json"),
                    str(assets.root),
                ],
                None,
                None,
                False,
                None,
                root,
                None,
                remaining,
                environment,
            )
        return consume_result(result, _scoring_exchange_limit())


def _request_json(request: DenseRequest | RerankRequest, assets: PreparedAssets) -> str:
    return json.dumps(
        {
            "request": request.model_dump(mode="json"),
            "manifest": assets.manifest.model_dump(mode="json"),
            "batch_size": policy.SCORING_BATCH_SIZE,
        }
    )


def consume_result(
    result: CommandResult, limit: int, operation: str = "scorer"
) -> bytes:
    try:
        if result.returncode:
            raise ValueError(
                f"Local memory {operation} failed with exit {result.returncode}: {result.stderr_text[:2000]}"
            )
        if result.stdout_path is not None:
            return read_contained_bytes(
                result.stdout_path.parent, result.stdout_path.name, limit
            )
        payload = result.stdout_text.encode("utf-8")
        if len(payload) > limit:
            raise ValueError(
                "Local memory scorer output exceeded its bounded allowance."
            )
        return payload
    finally:
        result.cleanup_stream_files()
        if any(
            path is not None and path.exists()
            for path in (result.stdout_path, result.stderr_path)
        ):
            raise RuntimeError(
                "Local memory scorer capture cleanup could not be confirmed."
            )


def memory_working_directory(prefix: str) -> TemporaryDirectory[str]:
    """Create worker files under a physical path accepted by protected reads."""
    return TemporaryDirectory(prefix=prefix, dir=Path(gettempdir()).resolve())


def scorer_environment(root: Path) -> ChildProcessEnvironment:
    """Keep numerical and package-tool caches inside the owned temporary tree."""
    return ChildProcessEnvironment(
        set={
            "HOME": str(root / "home"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PIP_CACHE_DIR": str(root / "pip"),
            "PIP_CONFIG_FILE": "/dev/null",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            "UV_CACHE_DIR": str(root / "uv"),
            "UV_OFFLINE": "1",
            "UV_NO_CONFIG": "1",
            "UV_LINK_MODE": "copy",
            "UV_PYTHON_DOWNLOADS": "never",
            "XDG_CONFIG_HOME": str(root / "config"),
            "XDG_CACHE_HOME": str(root / "cache"),
            "XDG_DATA_HOME": str(root / "data"),
            "OPENBLAS_NUM_THREADS": "1",
            "ORT_DISABLE_TELEMETRY": "1",
            "TOKENIZERS_PARALLELISM": "false",
            "OMP_NUM_THREADS": "1",
            "MKL_NUM_THREADS": "1",
        },
        unset=tuple(
            name
            for name in os.environ
            if name.startswith(("PIP_", "UV_", "PYTHON"))
            and name
            not in {
                "PYTHONDONTWRITEBYTECODE",
                "PIP_CACHE_DIR",
                "PIP_CONFIG_FILE",
                "PIP_DISABLE_PIP_VERSION_CHECK",
                "UV_CACHE_DIR",
                "UV_OFFLINE",
                "UV_NO_CONFIG",
                "UV_LINK_MODE",
                "UV_PYTHON_DOWNLOADS",
            }
        )
        + ("VIRTUAL_ENV",),
    )

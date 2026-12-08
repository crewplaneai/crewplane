"""Own the complete online transfer lifetime with the existing process supervisor."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from functools import partial
from pathlib import Path

from crewplane.architecture.contracts import CommandResult
from crewplane.artifacts.memory.asset_acquisition import (
    AcquisitionRequest,
    acquire_bundle,
)
from crewplane.artifacts.memory.asset_profile import ReleaseProfile, RuntimeLock
from crewplane.artifacts.memory.io import copy_memory_assets
from crewplane.runtime.agent.invocation.command import run_command_once

from .scoring import consume_result, memory_working_directory, scorer_environment

_ACQUISITION_RECEIPT_LIMIT_BYTES = 1024**2
_ACQUISITION_TIMEOUT_EXIT_STATUS = 124


async def acquire_assets(
    profile: ReleaseProfile,
    runtime: RuntimeLock,
    destination: Path,
    from_dir: Path | None,
    deadline: float,
) -> None:
    """Acquire pinned assets into the destination before the monotonic deadline.

    Copy from the offline bundle at `from_dir`, or run the download child if
    `from_dir` is None. `deadline` is an absolute time on the `time.monotonic()`
    clock. Cancellation waits for the offline worker or for the supervisor's
    attempt to stop the child. If child shutdown cannot be confirmed, the drain
    failure is retained in the exception chain.
    """
    if from_dir is not None:
        await copy_memory_assets(
            partial(acquire_bundle, profile, runtime, destination, from_dir, deadline)
        )
        return
    if deadline <= time.monotonic():
        raise TimeoutError("Memory init deadline expired before asset acquisition.")
    with memory_working_directory("crewplane-memory-acquire-") as temporary:
        working = Path(temporary)
        request = working / "request.json"
        request.write_text(
            AcquisitionRequest(profile=profile, deadline=deadline).model_dump_json(),
            encoding="utf-8",
            newline="\n",
        )
        result = await _run_acquisition_child(request, destination, deadline)
        _validate_acquisition_receipt(result, profile)


async def _run_acquisition_child(
    request: Path, destination: Path, deadline: float
) -> CommandResult:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Memory init deadline expired before asset acquisition.")
    working = request.parent
    try:
        async with asyncio.timeout(remaining):
            return await run_command_once(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-m",
                    "crewplane.artifacts.memory.asset_acquisition",
                    str(request),
                    str(destination),
                ],
                None,
                None,
                False,
                None,
                working,
                None,
                None,
                scorer_environment(working),
            )
    except TimeoutError as error:
        raise TimeoutError("Memory asset acquisition timed out.") from error


def _validate_acquisition_receipt(
    result: CommandResult, profile: ReleaseProfile
) -> None:
    try:
        payload = consume_result(
            result, _ACQUISITION_RECEIPT_LIMIT_BYTES, "asset acquisition"
        )
    except ValueError as error:
        if result.returncode == _ACQUISITION_TIMEOUT_EXIT_STATUS:
            raise TimeoutError("Memory asset acquisition timed out.") from error
        raise
    if json.loads(payload) != {"acquired": profile.digest}:
        raise ValueError("Asset acquisition returned an invalid receipt.")

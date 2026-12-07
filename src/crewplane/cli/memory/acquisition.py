"""Own the complete online transfer lifetime with the existing process supervisor."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from functools import partial
from pathlib import Path

from crewplane.artifacts.memory.asset_acquisition import (
    AcquisitionRequest,
    acquire_bundle,
)
from crewplane.artifacts.memory.asset_profile import ReleaseProfile, RuntimeLock
from crewplane.artifacts.memory.io import copy_memory_assets
from crewplane.runtime.agent.invocation.command import run_command_once

from .scoring import consume_result, memory_working_directory, scorer_environment


async def acquire_assets(
    profile: ReleaseProfile,
    runtime: RuntimeLock,
    destination: Path,
    from_dir: Path | None,
    deadline: float,
) -> None:
    """Finish owned copying/child draining before the installation can be removed."""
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
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Memory init deadline expired before asset acquisition.")
        try:
            async with asyncio.timeout(remaining):
                result = await run_command_once(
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
        try:
            payload = consume_result(result, 1024**2, "asset acquisition")
        except ValueError as error:
            if result.returncode == 124:
                raise TimeoutError("Memory asset acquisition timed out.") from error
            raise
        if json.loads(payload) != {"acquired": profile.digest}:
            raise ValueError("Asset acquisition returned an invalid receipt.")

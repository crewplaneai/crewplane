"""Provision exact wheel-only scorer environments with the existing supervisor."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import shutil
import sys
import time
from pathlib import Path

from crewplane.artifacts.memory.asset_profile import ReleaseProfile, RuntimeLock
from crewplane.artifacts.memory.runtime_integrity import trusted_base_python
from crewplane.artifacts.memory.scoring_assets import PreparedAssets
from crewplane.core.memory import policy
from crewplane.runtime.agent.invocation.command import run_command_once

from .scoring import consume_result, memory_working_directory, scorer_environment


async def provision_runtime(
    generation: Path, runtime: RuntimeLock, deadline: float
) -> Path:
    """Create a stable-path venv and install only already authenticated local wheels."""
    installer = _installer_command(generation / "runtime/bin/python")
    with memory_working_directory("crewplane-memory-install-") as temporary:
        working = Path(temporary)
        await _run(
            [
                str(trusted_base_python()),
                "-I",
                "-m",
                "venv",
                "--copies",
                "--without-pip",
                str(generation / "runtime"),
            ],
            working,
            deadline,
        )
        requirements = working / "requirements.txt"
        requirements.write_text(
            "\n".join(
                f"{package.name}=={package.version} --hash=sha256:{package.sha256}"
                for package in runtime.packages
            )
            + "\n",
            encoding="utf-8",
            newline="\n",
        )
        await _run(
            [
                *installer,
                "--no-index",
                "--find-links",
                str(generation / "wheelhouse"),
                "--require-hashes",
                "--only-binary=:all:",
                "--no-deps",
                "--no-compile",
                "-r",
                str(requirements),
            ],
            working,
            deadline,
        )
    return generation / "runtime/bin/python"


def _installer_command(interpreter: Path) -> list[str]:
    uv = shutil.which("uv")
    if uv is not None:
        return [uv, "pip", "install", "--python", str(interpreter)]
    if importlib.util.find_spec("pip") is not None:
        return [
            sys.executable,
            "-I",
            "-m",
            "pip",
            "--python",
            str(interpreter),
            "install",
        ]
    raise ValueError(
        "Memory init requires pip or uv package tooling; no environment was changed."
    )


async def verify_runtime(
    assets: PreparedAssets,
    profile: ReleaseProfile,
    runtime: RuntimeLock,
    deadline: float,
) -> None:
    """Import exact locked versions, verify graphs, and infer local synthetic inputs."""
    if assets.interpreter is None:
        raise ValueError("Managed memory interpreter is missing.")
    with memory_working_directory("crewplane-memory-verify-") as temporary:
        working = Path(temporary)
        request = working / "verify.json"
        request.write_text(
            json.dumps(
                {
                    "operation": "verify",
                    "manifest": profile.manifest.model_dump(mode="json"),
                    "runtime": runtime.model_dump(mode="json"),
                    "batch_size": policy.SCORING_BATCH_SIZE,
                }
            ),
            encoding="utf-8",
            newline="\n",
        )
        result = await _run(
            [
                str(assets.interpreter),
                "-I",
                "-B",
                str(Path(__file__).with_name("scorer_entry.py")),
                str(policy.SCORING_MEMORY_BYTES),
                str(request),
                str(assets.root),
            ],
            working,
            min(deadline, time.monotonic() + policy.SCORING_TIMEOUT_SECONDS),
        )
        if json.loads(result) != {
            "verified": ["runtime", "graphs", "encoder", "reranker"]
        }:
            raise ValueError(
                "Managed runtime verification returned an invalid receipt."
            )


async def _run(command: list[str], root: Path, deadline: float) -> bytes:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Memory init deadline expired before runtime invocation.")
    try:
        async with asyncio.timeout(remaining):
            result = await run_command_once(
                command,
                None,
                None,
                False,
                None,
                root,
                None,
                remaining,
                scorer_environment(root),
            )
    except TimeoutError as error:
        raise TimeoutError("Memory managed runtime setup timed out.") from error
    return consume_result(result, 1024**2)

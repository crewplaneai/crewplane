"""Test-owned executable and configuration for Antigravity integration tests."""

import json
import sys
from pathlib import Path

from crewplane.core.config import AgentConfig, Config
from tests.helpers.cli_provider import provider_config


def install_fake_agy(root: Path) -> Path:
    program = (
        Path(__file__).resolve().parents[1] / "fixtures/providers/antigravity_cli.py"
    )
    executable = root / "agy"
    executable.write_bytes(f"#!{sys.executable}\n".encode() + program.read_bytes())
    executable.chmod(0o755)
    return executable


def configured_provider(root: Path) -> Config:
    executable = install_fake_agy(root)
    return provider_config(
        AgentConfig(
            cli_cmd=[str(executable)],
            provider_kind="antigravity",
            default_model="agent-slug",
            environment={"AGY_TEST_ROOT": str(root), "AGY_TEST_AGENT": "synthetic"},
        ),
        {},
    )


def calls(root: Path) -> list[dict[str, object]]:
    return [
        json.loads(line) for line in (root / "calls.jsonl").read_bytes().splitlines()
    ]

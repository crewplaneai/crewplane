from __future__ import annotations

import asyncio
import json
from pathlib import Path

from crewplane.architecture.contracts import (
    AgentInvoker,
    CanonicalIntegrationConfig,
    InvocationContext,
    InvokerAdapterCapabilities,
    JsonObject,
)
from crewplane.core.config import Config
from crewplane.version import SCHEMA_VERSION

from .mock_invoker import MockAgentInvoker, parse_options
from .mock_invoker.fixtures import fixture_candidates
from .mock_invoker.outputs import OutputResolution
from .mock_invoker.selectors import selector_to_json

__all__ = ["MemoryRecallMockInvoker", "MockInvokerAdapter"]


class MockInvokerAdapter:
    """Create deterministic mock invokers for local orchestration runs."""

    default_fixture: Path | None = None

    @staticmethod
    def canonicalize_options(
        implementation: str,
        resolved_identity: str,
        options: JsonObject | None = None,
    ) -> CanonicalIntegrationConfig:
        parsed = parse_options(options)
        canonical_options: JsonObject = {
            "delay_seconds": parsed.delay_seconds,
            "fail_when": [selector_to_json(selector) for selector in parsed.fail_when],
            "observation_delay_seconds": parsed.observation_delay_seconds,
            "output_dir": parsed.output_dir,
            "output_mode": parsed.output_mode,
            "seed": parsed.seed,
            "strict_file_mode": parsed.strict_file_mode,
        }
        return CanonicalIntegrationConfig(
            implementation=implementation,
            resolved_identity=resolved_identity,
            options=canonical_options,
            option_scopes={key: "execution" for key in canonical_options},
            capabilities=InvokerAdapterCapabilities.workspace_supported(
                launch_mode="mock_no_child_process",
                controlled_child_environment=False,
            ).as_dict(),
        )

    @classmethod
    def create_invoker(
        cls,
        config: Config,
        options: JsonObject | None = None,
    ) -> AgentInvoker:
        """Build a mock invoker from the configured integration options."""

        _validate_config(config)
        return MockAgentInvoker(
            options=parse_options(options, canonical=True),
            default_fixture=cls.default_fixture,
        )


class MemoryExtractionMockAdapter(MockInvokerAdapter):
    """Use the packaged empty lesson fixture when the extraction child generates output."""

    default_fixture = (
        Path(__file__).resolve().parents[2] / "resources/memory/mock/extract.md"
    )


class MemoryRecallMockInvoker(MockAgentInvoker):
    async def _resolve_output(
        self, prompt: str, context: InvocationContext | None
    ) -> OutputResolution:
        if self._options.observation_delay_seconds:
            await asyncio.sleep(self._options.observation_delay_seconds)
        return await asyncio.to_thread(self.resolve_selection, prompt, context)

    def resolve_selection(
        self, prompt: str, context: InvocationContext | None
    ) -> OutputResolution:
        if self._options.output_mode == "file" and self._options.output_dir:
            if self._options.strict_file_mode:
                return self._resolve_file_mode(prompt, context)
            for path in fixture_candidates(Path(self._options.output_dir), context):
                if path.is_file():
                    return OutputResolution.from_fixture(path)
        tasks, _ = json.JSONDecoder().raw_decode(
            prompt.partition("### Tasks")[2].lstrip()
        )
        response = {
            "schema_version": SCHEMA_VERSION,
            "selections": [
                {"target_id": task["target_id"], "section_ids": []}
                for task in tasks["targets"]
            ],
        }
        return OutputResolution(
            content="```crewplane-memory-recall\n" + json.dumps(response) + "\n```",
            source="memory_recall",
        )


class MemoryRecallMockAdapter(MockInvokerAdapter):
    """Explicit fixture selections or a valid abstention for every task."""

    @classmethod
    def create_invoker(
        cls, config: Config, options: JsonObject | None = None
    ) -> AgentInvoker:
        _validate_config(config)
        return MemoryRecallMockInvoker(options=parse_options(options, canonical=True))


def _validate_config(config: Config) -> None:
    if not isinstance(config, Config):
        raise TypeError("config must be a Config instance")

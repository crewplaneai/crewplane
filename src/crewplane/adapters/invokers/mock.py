from __future__ import annotations

from pathlib import Path

__all__ = ["MockInvokerAdapter"]

from crewplane.architecture.contracts import (
    AgentInvoker,
    CanonicalIntegrationConfig,
    InvokerAdapterCapabilities,
    JsonObject,
)
from crewplane.core.config import Config

from .mock_invoker import MockAgentInvoker, parse_options
from .mock_invoker.selectors import selector_to_json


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


def _validate_config(config: Config) -> None:
    if not isinstance(config, Config):
        raise TypeError("config must be a Config instance")

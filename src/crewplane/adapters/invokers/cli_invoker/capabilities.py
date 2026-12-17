from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

from crewplane.architecture.contracts import (
    InvocationContext,
    InvocationPlan,
    LogPresentationDescriptor,
    ProviderKind,
)
from crewplane.architecture.contracts.provider_log import build_provider_log_header
from crewplane.core.config import AgentConfig

from . import command_strategy
from .capability import CliInvocationRequest, CliProviderCapability
from .providers import (
    antigravity,
    claude,
    codex,
    copilot,
    deepseek,
    gemini,
    generic,
    kilo,
    opencode,
    pi,
)

CAPABILITIES: dict[str, CliProviderCapability] = {
    ProviderKind.CLAUDE: claude.CLAUDE,
    ProviderKind.CODEX: codex.CODEX,
    ProviderKind.COPILOT: copilot.COPILOT,
    ProviderKind.GEMINI: gemini.GEMINI,
    ProviderKind.KILO: kilo.KILO,
    ProviderKind.PI: pi.PI,
    ProviderKind.DEEPSEEK: deepseek.DEEPSEEK,
    ProviderKind.OPENCODE: opencode.OPENCODE,
    ProviderKind.ANTIGRAVITY: antigravity.ANTIGRAVITY,
    ProviderKind.GENERIC: generic.GENERIC,
}


def get_cli_provider_capability(
    provider_kind: str,
    providers: Mapping[str, CliProviderCapability] | None = None,
) -> CliProviderCapability:
    """Fail explicitly when a schema family has no installed implementation."""
    try:
        return (CAPABILITIES if providers is None else providers)[provider_kind]
    except KeyError as exc:
        raise ValueError(
            f"No CLI capability registered for {provider_kind!r}."
        ) from exc


def cli_reasoning_default(
    agent: AgentConfig, default: str | None, working_directory: Path
) -> str | None:
    """Apply an optional effort only when the configured CLI can accept it."""
    if default is None or agent.provider_kind not in (
        ProviderKind.CODEX,
        ProviderKind.CLAUDE,
    ):
        return None
    request = CliInvocationRequest(
        config=agent,
        model=agent.default_model,
        requested_reasoning=default,
        working_directory=working_directory,
        command_strategy=command_strategy.command_strategy(),
    )
    capability = get_cli_provider_capability(agent.provider_kind)
    try:
        capability.validate_request(request)
    except (ValueError, RecursionError):
        # Native settings and wrappers can preclude adding a reasoning argument.
        return None
    return default


def build_cli_invocation_plan(
    config: AgentConfig,
    model: str | None,
    prompt: str,
    output_file: Path,
    invocation_context: InvocationContext | None = None,
    working_directory: Path | None = None,
    providers: Mapping[str, CliProviderCapability] | None = None,
) -> InvocationPlan:
    """Validate before allocation, then transfer ownership of a complete plan."""
    strategy = command_strategy.command_strategy()
    capability = get_cli_provider_capability(config.provider_kind, providers)
    request = CliInvocationRequest(
        config=config,
        command_strategy=strategy,
        model=model,
        requested_reasoning=(
            invocation_context.requested_reasoning
            if invocation_context is not None
            else None
        ),
        working_directory=working_directory,
    )
    capability.validate_request(request)
    command = capability.build_command(request, prompt)
    try:
        launch_command = strategy.prepare_arguments(command.cmd, request)
        return InvocationPlan(
            cmd=launch_command,
            stdin_data=command.stdin_data,
            structured_output_file=command.structured_output_file,
            output_extractor=capability.output_extractor,
            usage_decoder=capability.usage_decoder,
            quota_classifier=capability.quota_classifier,
            failure_classifier=capability.failure_classifier,
            log_header=build_provider_log_header(
                started_at=datetime.now(UTC).isoformat(),
                cli_executable=command.cmd[0],
                model=model,
                output_file=output_file,
                requested_reasoning=request.requested_reasoning,
            ),
            one_shot_failure_retry=capability.one_shot_failure_retry,
            supports_output_idle_timeout=capability.supports_output_idle_timeout,
        )
    except BaseException:
        if command.structured_output_file is not None:
            command.structured_output_file.unlink(missing_ok=True)
        raise


def build_cli_log_presentation(
    config: AgentConfig,
    providers: Mapping[str, CliProviderCapability] | None = None,
) -> LogPresentationDescriptor:
    """Return display-only log metadata declared by the provider capability."""
    capability = get_cli_provider_capability(config.provider_kind, providers)
    return LogPresentationDescriptor(
        format=capability.log_presentation_format,
        profile=capability.log_presentation_profile,
    )

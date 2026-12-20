from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

from crewplane.architecture.contracts import (
    EventType,
    InvocationContext,
    InvocationDiagnostic,
    InvocationProcessEvent,
    LogLevel,
    RuntimeLogValue,
)
from crewplane.architecture.contracts.checks import CheckCapture
from crewplane.architecture.ports import (
    ArtifactStorePort,
    ProviderProcessInvocation,
    ProviderProcessPublication,
    ProviderProcessStorePort,
)
from crewplane.core.config import AgentConfig
from crewplane.observability.timing import ElapsedTimer
from crewplane.runtime.agent.usage import (
    InvocationUsage,
    build_fallback_usage_from_output_file,
)

from ..activity.events import (
    InvocationEventCapture,
    InvocationMetadata,
    emit_invocation_event,
    emit_runtime_log,
    failure_event_fields,
    safe_error_message,
)
from ..activity.telemetry import ExecutionTelemetry
from ..publication_registry import RuntimePublicationRegistry
from .display import (
    ProviderCallDisplay,
    provider_console_message_sink,
)


def build_invocation_context(
    telemetry: ExecutionTelemetry | None,
    metadata: InvocationMetadata,
    display: ProviderCallDisplay,
    output: ArtifactStorePort,
    runtime_publications: RuntimePublicationRegistry,
    on_provider_process_state_published: (
        Callable[[ProviderProcessPublication], None] | None
    ) = None,
) -> tuple[InvocationContext, InvocationEventCapture]:
    capture = InvocationEventCapture()
    diagnostics = None

    def record_checks(checks: CheckCapture) -> None:
        capture.checks = checks

    def record_usage(usage: InvocationUsage) -> None:
        capture.usage = usage

    process_invocation = ProviderProcessInvocation(
        node_id=metadata.node_id,
        task_id=metadata.task_id,
        provider=metadata.provider,
        role=metadata.role,
        audit_round_num=metadata.audit_round_num,
        round_num=metadata.round_num,
    )

    process_event_sink = None
    if isinstance(output, ProviderProcessStorePort):

        def record_process_event(event: InvocationProcessEvent) -> None:
            with runtime_publications.transaction():
                publication = output.write_provider_process_event(
                    process_invocation,
                    event,
                )
                runtime_publications.publish(
                    publication.path,
                    publication.signature,
                    recovery_source=publication.path,
                )
                if on_provider_process_state_published is not None:
                    on_provider_process_state_published(publication)

        process_event_sink = record_process_event

    if telemetry is not None:
        event_context = metadata.event_context()

        def diagnostics_sink(diagnostic: InvocationDiagnostic) -> None:
            emit_runtime_log(
                telemetry,
                diagnostic.level,
                diagnostic.message,
                diagnostic.operation,
                context=event_context,
                attributes=diagnostic.attributes,
            )

        diagnostics = diagnostics_sink
    return (
        InvocationContext(
            node_id=metadata.node_id,
            task_id=metadata.task_id,
            provider=metadata.provider,
            role=metadata.role,
            requested_reasoning=metadata.requested_reasoning,
            audit_round_num=metadata.audit_round_num,
            round_num=metadata.round_num,
            findings_enabled=metadata.findings_enabled,
            diagnostics=diagnostics,
            usage_recorder=record_usage,
            check_recorder=record_checks,
            console_message_sink=provider_console_message_sink(display),
            process_event_sink=process_event_sink,
        ),
        capture,
    )


def emit_provider_invocation_failure_event(
    telemetry: ExecutionTelemetry | None,
    agent_config: AgentConfig | None,
    invocation_metadata: InvocationMetadata | None,
    event_capture: InvocationEventCapture,
    timer: ElapsedTimer | None,
    exc: Exception,
    prompt: str,
    output_file: Path,
) -> None:
    if agent_config is None or invocation_metadata is None:
        return

    duration_ms = timer.elapsed_milliseconds if timer is not None else None
    try:
        emit_invocation_event(
            telemetry,
            EventType.INVOCATION_FAILED,
            invocation_metadata,
            duration_ms=duration_ms,
            error=safe_error_message(exc),
            usage=resolve_invocation_usage(
                capture=event_capture,
                agent_config=agent_config,
                prompt=prompt,
                output_file=output_file,
            ),
            **failure_event_fields(exc),
        )
    except Exception as telemetry_exc:
        exc.add_note(f"invocation failure telemetry failed: {telemetry_exc}")


def emit_artifact_capture_event(
    telemetry: ExecutionTelemetry | None,
    invocation_metadata: InvocationMetadata | None,
    operation: str,
    message: str,
    attributes: Mapping[str, RuntimeLogValue] | None = None,
) -> None:
    if telemetry is None or invocation_metadata is None:
        return
    emit_runtime_log(
        telemetry,
        LogLevel.WARNING,
        message,
        operation,
        context=invocation_metadata.event_context(),
        attributes=attributes,
    )


def resolve_invocation_usage(
    capture: InvocationEventCapture,
    agent_config: AgentConfig,
    prompt: str,
    output_file: Path,
) -> InvocationUsage:
    if capture.usage is not None:
        return capture.usage
    return build_fallback_usage_from_output_file(prompt, output_file, agent_config)

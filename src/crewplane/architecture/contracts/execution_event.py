from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum, unique
from time import monotonic
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, Protocol, TypeIs, cast, get_args, override

from crewplane.architecture.contracts.invocation import (
    OutputExtractionStatus,
    RuntimeLogValue,
)
from crewplane.core.value_checks import optional_strict_int
from crewplane.core.workflow.keywords import ProviderRole

from .checks import CheckCapture
from .json import JsonObject
from .logging import LogLevel

if TYPE_CHECKING:
    from .observer import TopologyNode


@unique
class EventType(StrEnum):
    WORKFLOW_STARTED = "workflow_started"
    WORKFLOW_FINISHED = "workflow_finished"
    WORKFLOW_FAILED = "workflow_failed"
    WORKFLOW_CANCELLED = "workflow_cancelled"

    TOPOLOGY_EXPANDED = "topology_expanded"

    NODE_STARTED = "node_started"
    NODE_FINISHED = "node_finished"
    NODE_FAILED = "node_failed"
    NODE_BLOCKED = "node_blocked"

    INVOCATION_STARTED = "invocation_started"
    INVOCATION_FINISHED = "invocation_finished"
    INVOCATION_FAILED = "invocation_failed"

    WORKSPACE_CONTEXT_RECORDED = "workspace_context_recorded"
    RUNTIME_LOG = "runtime_log"


WorkflowEventType = Literal[
    EventType.WORKFLOW_STARTED,
    EventType.WORKFLOW_FINISHED,
    EventType.WORKFLOW_FAILED,
    EventType.WORKFLOW_CANCELLED,
]
NodeEventType = Literal[
    EventType.NODE_STARTED,
    EventType.NODE_FINISHED,
    EventType.NODE_FAILED,
    EventType.NODE_BLOCKED,
]
InvocationEventType = Literal[
    EventType.INVOCATION_STARTED,
    EventType.INVOCATION_FINISHED,
    EventType.INVOCATION_FAILED,
]
WorkspaceEventType = Literal[EventType.WORKSPACE_CONTEXT_RECORDED]


_WORKFLOW_EVENT_TYPES: frozenset[WorkflowEventType] = frozenset(
    get_args(WorkflowEventType)
)
_NODE_EVENT_TYPES: frozenset[NodeEventType] = frozenset(get_args(NodeEventType))
_INVOCATION_EVENT_TYPES: frozenset[InvocationEventType] = frozenset(
    get_args(InvocationEventType)
)


def is_workflow_event_type(event_type: EventType) -> TypeIs[WorkflowEventType]:
    """Return whether an event type belongs to the workflow category."""

    return event_type in _WORKFLOW_EVENT_TYPES


def is_node_event_type(event_type: EventType) -> TypeIs[NodeEventType]:
    """Return whether an event type belongs to the node category."""

    return event_type in _NODE_EVENT_TYPES


def is_invocation_event_type(
    event_type: EventType,
) -> TypeIs[InvocationEventType]:
    """Return whether an event type belongs to the invocation category."""

    return event_type in _INVOCATION_EVENT_TYPES


TERMINAL_WORKFLOW_EVENT_TYPES: frozenset[WorkflowEventType] = frozenset(
    {
        EventType.WORKFLOW_FINISHED,
        EventType.WORKFLOW_FAILED,
        EventType.WORKFLOW_CANCELLED,
    }
)


@dataclass(frozen=True)
class EventPayload:
    """Base payload for a typed execution event variant."""

    def as_event_fields(self) -> JsonObject:
        return {}


@dataclass(frozen=True)
class WorkflowEventPayload(EventPayload):
    """Payload for workflow lifecycle events."""

    error: str | None = None

    @override
    def as_event_fields(self) -> JsonObject:
        return {"error": self.error}


@dataclass(frozen=True)
class NodeEventPayload(EventPayload):
    """Payload for node lifecycle events."""

    error: str | None = None

    @override
    def as_event_fields(self) -> JsonObject:
        return {"error": self.error}


@dataclass(frozen=True)
class TopologyExpansionPayload(EventPayload):
    group_id: str
    item_count: int
    additions: tuple[TopologyNode, ...]
    group_dependencies: tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.group_id or type(self.item_count) is not int or self.item_count < 0:
            raise ValueError(
                "Expansion events require group identity and nonnegative item count"
            )
        if len({node.id for node in self.additions}) != len(self.additions):
            raise ValueError("Expansion event contains duplicate nodes")

    @override
    def as_event_fields(self) -> JsonObject:
        return {
            "group_id": self.group_id,
            "item_count": self.item_count,
            "group_dependencies": list(self.group_dependencies),
            "additions": [
                {
                    "id": node.id,
                    "mode": node.mode,
                    "dependencies": list(node.dependencies),
                    "providers": [
                        {
                            "provider": provider.provider,
                            "model": provider.model,
                            "role": provider.role,
                        }
                        for provider in node.providers
                    ],
                }
                for node in self.additions
            ],
        }


@dataclass(frozen=True)
class InvocationEventPayload(EventPayload):
    """Payload for invocation lifecycle events."""

    duration_ms: int | None = None
    error: str | None = None
    attempt_count: int | None = None
    cli_captured: bool | None = None
    output_extraction_status: OutputExtractionStatus | None = None
    provider_usage_status: str | None = None
    provider_tokens: Mapping[str, int | None] | None = None
    visible_estimate_tokens: int | None = None
    visible_estimate_method: str | None = None
    visible_estimate_is_lower_bound: bool | None = None
    configured_cost_usd: float | None = None
    invocation_cost_confidence: str | None = None
    usage_parse_error: str | None = None
    failure_kind: str | None = None
    failure_phase: str | None = None
    failure_source: str | None = None
    failure_advice: str | None = None
    provider_usage_report_count: int | None = None
    checks: CheckCapture | None = None

    def __post_init__(self) -> None:
        if self.provider_tokens is not None:
            object.__setattr__(
                self,
                "provider_tokens",
                MappingProxyType(dict(self.provider_tokens)),
            )

    @override
    def as_event_fields(self) -> JsonObject:
        return {
            **({"checks": self.checks.model_dump(mode="json")} if self.checks else {}),
            "attempt_count": self.attempt_count,
            "cli_captured": self.cli_captured,
            "output_extraction_status": self.output_extraction_status,
            "provider_usage_status": self.provider_usage_status,
            "provider_usage_report_count": self.provider_usage_report_count,
            "provider_tokens": (
                cast(JsonObject, dict(self.provider_tokens))
                if self.provider_tokens is not None
                else None
            ),
            "visible_estimate_tokens": self.visible_estimate_tokens,
            "visible_estimate_method": self.visible_estimate_method,
            "visible_estimate_is_lower_bound": self.visible_estimate_is_lower_bound,
            "configured_cost_usd": self.configured_cost_usd,
            "invocation_cost_confidence": self.invocation_cost_confidence,
            "usage_parse_error": self.usage_parse_error,
            "failure_kind": self.failure_kind,
            "failure_phase": self.failure_phase,
            "failure_source": self.failure_source,
            "failure_advice": self.failure_advice,
            "duration_ms": self.duration_ms,
            "error": self.error,
        }


@dataclass(frozen=True)
class WorkspaceEventPayload(EventPayload):
    """Payload for workspace facts linked to an invocation."""

    status: str | None = None
    workspace_kind: str | None = None
    workspace_logical_worktree_name: str | None = None
    workspace_materialization: str | None = None
    workspace_source_kind: str | None = None
    workspace_source_node_id: str | None = None
    workspace_source_commit: str | None = None
    workspace_source_tree: str | None = None
    worktree_contract_mode: str | None = None
    worktree_contract_schema_version: str | None = None
    workspace_state_path: str | None = None
    workspace_writable: bool | None = None
    workspace_lineage_producer: bool | None = None
    workspace_child_environment_required: bool | None = None
    workspace_child_environment_applied: bool | None = None

    @override
    def as_event_fields(self) -> JsonObject:
        return {
            "status": self.status,
            "workspace_kind": self.workspace_kind,
            "workspace_logical_worktree_name": self.workspace_logical_worktree_name,
            "workspace_materialization": self.workspace_materialization,
            "workspace_source_kind": self.workspace_source_kind,
            "workspace_source_node_id": self.workspace_source_node_id,
            "workspace_source_commit": self.workspace_source_commit,
            "workspace_source_tree": self.workspace_source_tree,
            "worktree_contract_mode": self.worktree_contract_mode,
            "worktree_contract_schema_version": self.worktree_contract_schema_version,
            "workspace_state_path": self.workspace_state_path,
            "workspace_writable": self.workspace_writable,
            "workspace_lineage_producer": self.workspace_lineage_producer,
            "workspace_child_environment_required": (
                self.workspace_child_environment_required
            ),
            "workspace_child_environment_applied": (
                self.workspace_child_environment_applied
            ),
        }


@dataclass(frozen=True)
class RuntimeLogEventPayload(EventPayload):
    """Payload for runtime log events."""

    level: LogLevel
    message: str
    operation: str
    attributes: Mapping[str, RuntimeLogValue] | None = None
    duration_ms: int | None = None
    error: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "level", LogLevel(self.level))
        if self.attributes is not None:
            object.__setattr__(
                self,
                "attributes",
                MappingProxyType(dict(self.attributes)),
            )

    @override
    def as_event_fields(self) -> JsonObject:
        return {
            "level": self.level.value,
            "message": self.message,
            "operation": self.operation,
            "attributes": (
                cast(JsonObject, dict(self.attributes))
                if self.attributes is not None
                else None
            ),
            "duration_ms": self.duration_ms,
            "error": self.error,
        }


@dataclass(frozen=True)
class ExecutionEventContext:
    """Shared context fields common to all execution event variants."""

    workflow_name: str
    run_id: str
    node_id: str | None = None
    provider: str | None = None
    role: ProviderRole | None = None
    model: str | None = None
    requested_reasoning: str | None = None
    task_id: str | None = None
    audit_round_num: int | None = None
    round_num: int | None = None
    output_file: str | None = None
    log_file: str | None = None
    log_presentation_format: str | None = None
    log_presentation_profile: str | None = None

    def __post_init__(self) -> None:
        if self.role is not None:
            object.__setattr__(self, "role", ProviderRole(self.role))

    def as_event_fields(self) -> JsonObject:
        return {
            "node_id": self.node_id,
            "provider": self.provider,
            "role": self.role.value if self.role is not None else None,
            "model": self.model,
            "requested_reasoning": self.requested_reasoning,
            "task_id": self.task_id,
            "audit_round_num": self.audit_round_num,
            "round_num": self.round_num,
            "output_file": self.output_file,
            "log_file": self.log_file,
            "log_presentation_format": self.log_presentation_format,
            "log_presentation_profile": self.log_presentation_profile,
        }


def context_from_record(
    workflow_name: str,
    run_id: str,
    record: Mapping[str, object],
) -> ExecutionEventContext:
    return ExecutionEventContext(
        workflow_name=workflow_name,
        run_id=run_id,
        node_id=_string(record.get("node_id")),
        provider=_string(record.get("provider")),
        role=_provider_role(record.get("role")),
        model=_string(record.get("model")),
        requested_reasoning=_string(record.get("requested_reasoning")),
        task_id=_string(record.get("task_id")),
        audit_round_num=optional_strict_int(record.get("audit_round_num")),
        round_num=optional_strict_int(record.get("round_num")),
        output_file=_string(record.get("output_file")),
        log_file=_string(record.get("log_file")),
        log_presentation_format=_string(record.get("log_presentation_format")),
        log_presentation_profile=_string(record.get("log_presentation_profile")),
    )


def _string(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _provider_role(value: object) -> ProviderRole | None:
    role = _string(value)
    return ProviderRole(role) if role is not None else None


@dataclass(frozen=True)
class ExecutionEvent:
    """Single typed runtime event emitted by execution phases."""

    event_type: EventType
    workflow_name: str
    run_id: str
    context: ExecutionEventContext
    payload: EventPayload
    timestamp: float = field(default_factory=monotonic)
    timestamp_utc: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def __post_init__(self) -> None:
        supplied_event_type = self.event_type
        try:
            event_type = EventType(supplied_event_type)
        except (TypeError, ValueError) as error:
            raise ValueError(
                f"Unsupported execution event type: {supplied_event_type!r}."
            ) from error
        object.__setattr__(self, "event_type", event_type)
        if self.context.workflow_name != self.workflow_name:
            raise ValueError("Execution event workflow mismatch in context.")
        if self.context.run_id != self.run_id:
            raise ValueError("Execution event run_id mismatch in context.")
        validate_payload_type(event_type, self.payload)


class EventSink(Protocol):
    """Callable event consumer used by runtime execution and observers."""

    def __call__(self, event: ExecutionEvent) -> None: ...


def emit_event(event_sink: EventSink | None, event: ExecutionEvent) -> None:
    """Emit an event when a sink is configured."""

    if event_sink is None:
        return
    event_sink(event)


def validate_payload_type(event_type: EventType, payload: EventPayload) -> None:
    expected_payload: type[EventPayload]
    match event_type:
        case _ if is_workflow_event_type(event_type):
            expected_payload = WorkflowEventPayload
        case _ if is_node_event_type(event_type):
            expected_payload = NodeEventPayload
        case _ if is_invocation_event_type(event_type):
            expected_payload = InvocationEventPayload
        case EventType.WORKSPACE_CONTEXT_RECORDED:
            expected_payload = WorkspaceEventPayload
        case EventType.TOPOLOGY_EXPANDED:
            expected_payload = TopologyExpansionPayload
        case EventType.RUNTIME_LOG:
            expected_payload = RuntimeLogEventPayload
        case _:
            raise ValueError(f"Unsupported execution event type: {event_type!r}.")
    if not isinstance(payload, expected_payload):
        raise ValueError(
            f"Execution event payload {payload.__class__.__name__} is not valid "
            f"for event_type '{event_type}'."
        )

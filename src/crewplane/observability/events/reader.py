from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import TypeIs, get_args

from pydantic import TypeAdapter, ValidationError

from crewplane.architecture.contracts import OutputExtractionStatus
from crewplane.architecture.contracts.checks import CheckCapture
from crewplane.architecture.contracts.execution_event import (
    TopologyExpansionPayload,
    context_from_record,
)
from crewplane.architecture.contracts.observer import TopologyNode
from crewplane.architecture.safe_files import contained_regular_file
from crewplane.core.value_checks import (
    is_nonnegative_int,
    is_strict_int,
    optional_strict_int,
)
from crewplane.observability.events.execution_event import (
    ExecutionEvent,
)
from crewplane.observability.events.inspection import (
    EventLogDiagnostic,
    EventLogInspection,
    inspection_event_problem,
    read_event_snapshot,
)
from crewplane.observability.events.payloads import (
    EventPayload,
    InvocationEventPayload,
    NodeEventPayload,
    RuntimeLogEventPayload,
    WorkflowEventPayload,
    WorkspaceEventPayload,
)
from crewplane.observability.events.types import (
    EventType,
    LogLevel,
    RuntimeLogValue,
    is_invocation_event_type,
    is_node_event_type,
    is_workflow_event_type,
)

_OUTPUT_EXTRACTION_STATUSES: frozenset[str] = frozenset(
    get_args(OutputExtractionStatus)
)


def read_event_log(event_log_path: Path) -> list[ExecutionEvent]:
    """Read valid execution events from one durable NDJSON event log."""
    safe_event_log = contained_regular_file(
        event_log_path.parent,
        event_log_path.name,
    )
    if safe_event_log is None:
        return []
    try:
        lines = safe_event_log.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    return [event for line in lines if (event := event_from_line(line)) is not None]


def inspect_event_log(
    event_log_path: Path, workflow_name: str, run_id: str
) -> EventLogInspection:
    """Retain validated events and disclose incomplete saved evidence."""
    try:
        snapshot = read_event_snapshot(event_log_path)
    except FileNotFoundError:
        return EventLogInspection(
            diagnostics=(EventLogDiagnostic("missing", "Saved event log is missing."),)
        )
    except OSError:
        return EventLogInspection(
            diagnostics=(
                EventLogDiagnostic(
                    "unreadable",
                    "Saved event log cannot be read safely; retry inspection.",
                ),
            )
        )
    except ValueError:
        return EventLogInspection(
            diagnostics=(
                EventLogDiagnostic(
                    "unsafe", "Saved event log is unsafe or changed; retry inspection."
                ),
            )
        )
    return _inspect_event_snapshot(snapshot, workflow_name, run_id)


def _inspect_event_snapshot(
    snapshot: bytes, workflow_name: str, run_id: str
) -> EventLogInspection:
    events: list[ExecutionEvent] = []
    diagnostics: list[EventLogDiagnostic] = []
    lines = snapshot.split(b"\n")
    for line_number, raw_line in enumerate(lines[:-1], 1):
        if not raw_line.strip():
            continue
        result = _inspect_event_line(raw_line, line_number, workflow_name, run_id)
        if isinstance(result, EventLogDiagnostic):
            diagnostics.append(result)
        else:
            events.append(result)
    if lines[-1].strip():
        diagnostics.append(
            EventLogDiagnostic(
                "partial",
                "Unfinished trailing event append; retry inspection.",
                len(lines),
            )
        )
    return EventLogInspection(tuple(events), tuple(diagnostics))


def _inspect_event_line(
    raw_line: bytes, line_number: int, workflow_name: str, run_id: str
) -> ExecutionEvent | EventLogDiagnostic:
    try:
        line = raw_line.decode("utf-8")
    except UnicodeDecodeError:
        return EventLogDiagnostic(
            "encoding", "Invalid UTF-8 in saved event record.", line_number
        )
    try:
        event = event_from_line(line)
    except (ValueError, OverflowError, OSError, RecursionError):
        event = None
    if event is None:
        return EventLogDiagnostic(
            "malformed", "Malformed saved event record.", line_number
        )
    if event.workflow_name != workflow_name or event.run_id != run_id:
        return EventLogDiagnostic(
            "identity", "Saved event workflow/run identity mismatch.", line_number
        )
    problem = inspection_event_problem(event, json.loads(line))
    if problem is not None:
        return EventLogDiagnostic(
            "invalid", f"Invalid saved event {problem}.", line_number
        )
    return event


def event_from_line(line: str) -> ExecutionEvent | None:
    """Decode one JSON object using the tolerant ``event_from_record`` contract.

    Return ``None`` for blank lines, invalid JSON syntax, non-object JSON, or
    rejected records. Optional-field normalization and timestamp fallback follow
    ``event_from_record``; strict saved-evidence validation is not performed.

    Only ``JSONDecodeError`` is caught here. Other parser failures, such as
    ``ValueError`` for oversized integer literals or ``RecursionError`` for deep
    nesting, and exceptions propagated by ``event_from_record`` escape.
    """
    if not line.strip():
        return None
    try:
        record = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(record, dict):
        return None
    return event_from_record(record)


def event_from_record(record: Mapping[str, object]) -> ExecutionEvent | None:
    """Decode a historical record without strict saved-evidence validation.

    Return ``None`` for an unknown or non-string event type, missing/non-string
    workflow, run, or timestamp fields, invalid required payload fields, or
    ``TypeError``/``ValueError`` during context or event construction. A non-null
    usage report count must be a nonnegative integer, excluding booleans.

    Missing or malformed optional fields generally become ``None``; an unknown
    string role rejects the record. Invalid token or runtime-attribute mappings
    become ``None`` as a whole. Preserve timestamp text, using ``0.0`` when ISO
    parsing or timestamp conversion raises ``ValueError``.

    Payload decoding occurs outside the context/event exception handler; its
    uncaught errors propagate, including numeric conversion ``OverflowError``.
    Timestamp ``OverflowError`` and ``OSError`` also propagate. Use
    ``inspect_event_log`` for strict timestamp, identity, and invocation checks.
    """
    raw_event_type = record.get("event_type")
    if not isinstance(raw_event_type, str):
        return None
    try:
        event_type = EventType(raw_event_type)
    except ValueError:
        return None
    workflow_name = _string(record.get("workflow_name"))
    run_id = _string(record.get("run_id"))
    timestamp_utc = _string(record.get("timestamp"))
    if workflow_name is None or run_id is None or timestamp_utc is None:
        return None
    payload = _payload_from_record(event_type, record)
    if payload is None:
        return None
    try:
        return ExecutionEvent(
            event_type=event_type,
            workflow_name=workflow_name,
            run_id=run_id,
            context=context_from_record(workflow_name, run_id, record),
            payload=payload,
            timestamp=_timestamp_value(timestamp_utc),
            timestamp_utc=timestamp_utc,
        )
    except (TypeError, ValueError):
        return None


def _payload_from_record(
    event_type: EventType,
    record: Mapping[str, object],
) -> EventPayload | None:
    match event_type:
        case _ if is_workflow_event_type(event_type):
            return _workflow_payload_from_record(record)
        case _ if is_node_event_type(event_type):
            return _node_payload_from_record(record)
        case _ if is_invocation_event_type(event_type):
            return _invocation_payload_from_record(record)
        case EventType.WORKSPACE_CONTEXT_RECORDED:
            return _workspace_payload_from_record(record)
        case EventType.TOPOLOGY_EXPANDED:
            return _topology_expansion_payload_from_record(record)
        case EventType.RUNTIME_LOG:
            return _runtime_log_payload_from_record(record)
    return None


def _topology_expansion_payload_from_record(
    record: Mapping[str, object],
) -> TopologyExpansionPayload | None:
    try:
        return TopologyExpansionPayload(
            group_id=TypeAdapter(str).validate_python(
                record.get("group_id"), strict=True
            ),
            item_count=TypeAdapter(int).validate_python(
                record.get("item_count"), strict=True
            ),
            additions=tuple(
                TypeAdapter(list[TopologyNode]).validate_python(record.get("additions"))
            ),
            group_dependencies=tuple(
                TypeAdapter(list[str]).validate_python(
                    record.get("group_dependencies"), strict=True
                )
            ),
        )
    except (ValidationError, ValueError, TypeError):
        return None


def _workflow_payload_from_record(
    record: Mapping[str, object],
) -> WorkflowEventPayload:
    return WorkflowEventPayload(error=_string(record.get("error")))


def _node_payload_from_record(record: Mapping[str, object]) -> NodeEventPayload:
    return NodeEventPayload(error=_string(record.get("error")))


def _invocation_payload_from_record(
    record: Mapping[str, object],
) -> InvocationEventPayload | None:
    raw_report_count = record.get("provider_usage_report_count")
    report_count = _report_count(raw_report_count)
    if raw_report_count is not None and report_count is None:
        return None
    try:
        checks = CheckCapture.from_event(
            record.get("checks"), record.get("attempt_count")
        )
    except ValueError:
        checks = CheckCapture(incomplete=True)
    return InvocationEventPayload(
        checks=checks,
        duration_ms=optional_strict_int(record.get("duration_ms")),
        error=_string(record.get("error")),
        attempt_count=optional_strict_int(record.get("attempt_count")),
        cli_captured=_boolean(record.get("cli_captured")),
        output_extraction_status=_output_extraction_status(
            record.get("output_extraction_status")
        ),
        provider_usage_status=_string(record.get("provider_usage_status")),
        provider_usage_report_count=report_count,
        provider_tokens=_integer_mapping(record.get("provider_tokens")),
        visible_estimate_tokens=optional_strict_int(
            record.get("visible_estimate_tokens")
        ),
        visible_estimate_method=_string(record.get("visible_estimate_method")),
        visible_estimate_is_lower_bound=_boolean(
            record.get("visible_estimate_is_lower_bound")
        ),
        configured_cost_usd=_float(record.get("configured_cost_usd")),
        invocation_cost_confidence=_string(record.get("invocation_cost_confidence")),
        usage_parse_error=_string(record.get("usage_parse_error")),
        failure_kind=_string(record.get("failure_kind")),
        failure_phase=_string(record.get("failure_phase")),
        failure_source=_string(record.get("failure_source")),
        failure_advice=_string(record.get("failure_advice")),
    )


def _workspace_payload_from_record(
    record: Mapping[str, object],
) -> WorkspaceEventPayload:
    return WorkspaceEventPayload(
        status=_string(record.get("status")),
        workspace_kind=_string(record.get("workspace_kind")),
        workspace_logical_worktree_name=_string(
            record.get("workspace_logical_worktree_name")
        ),
        workspace_materialization=_string(record.get("workspace_materialization")),
        workspace_source_kind=_string(record.get("workspace_source_kind")),
        workspace_source_node_id=_string(record.get("workspace_source_node_id")),
        workspace_source_commit=_string(record.get("workspace_source_commit")),
        workspace_source_tree=_string(record.get("workspace_source_tree")),
        worktree_contract_mode=_string(record.get("worktree_contract_mode")),
        worktree_contract_schema_version=_string(
            record.get("worktree_contract_schema_version")
        ),
        workspace_state_path=_string(record.get("workspace_state_path")),
        workspace_writable=_boolean(record.get("workspace_writable")),
        workspace_lineage_producer=_boolean(record.get("workspace_lineage_producer")),
        workspace_child_environment_required=_boolean(
            record.get("workspace_child_environment_required")
        ),
        workspace_child_environment_applied=_boolean(
            record.get("workspace_child_environment_applied")
        ),
    )


def _runtime_log_payload_from_record(
    record: Mapping[str, object],
) -> RuntimeLogEventPayload | None:
    level = _log_level(record.get("level"))
    message = _string(record.get("message"))
    operation = _string(record.get("operation"))
    if level is None or message is None or operation is None:
        return None
    return RuntimeLogEventPayload(
        level=level,
        message=message,
        operation=operation,
        attributes=_runtime_log_attributes(record.get("attributes")),
        duration_ms=optional_strict_int(record.get("duration_ms")),
        error=_string(record.get("error")),
    )


def _timestamp_value(timestamp_utc: str) -> float:
    try:
        return datetime.fromisoformat(timestamp_utc).timestamp()
    except ValueError:
        return 0.0


def _log_level(value: object) -> LogLevel | None:
    if not isinstance(value, str):
        return None
    try:
        return LogLevel(value)
    except ValueError:
        return None


def _output_extraction_status(value: object) -> OutputExtractionStatus | None:
    if _is_output_extraction_status(value):
        return value
    return None


def _is_output_extraction_status(
    value: object,
) -> TypeIs[OutputExtractionStatus]:
    return isinstance(value, str) and value in _OUTPUT_EXTRACTION_STATUSES


def _string(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _report_count(value: object) -> int | None:
    return value if is_nonnegative_int(value) else None


def _float(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    return None


def _boolean(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _integer_mapping(value: object) -> Mapping[str, int | None] | None:
    if not isinstance(value, dict):
        return None
    result: dict[str, int | None] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            return None
        if item is not None and not is_strict_int(item):
            return None
        result[key] = item
    return result


def _runtime_log_attributes(
    value: object,
) -> Mapping[str, RuntimeLogValue] | None:
    if not isinstance(value, dict):
        return None
    result: dict[str, RuntimeLogValue] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not _is_runtime_log_value(item):
            return None
        result[key] = item
    return result


def _is_runtime_log_value(value: object) -> TypeIs[RuntimeLogValue]:
    return value is None or isinstance(value, str | int | float | bool)

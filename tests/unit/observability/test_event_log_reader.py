from __future__ import annotations

import json
from pathlib import Path

import pytest

from crewplane.architecture.contracts import EventType, TopologyNode, WorkflowTopology
from crewplane.core.workflow.keywords import ProviderRole
from crewplane.observability.events import (
    ExecutionEventContext,
    apply_event,
    build_initial_state,
    event_from_line,
    event_from_record,
    execution_event_log_record,
    invocation_event,
    read_event_log,
)
from crewplane.observability.run_summary.token_aggregation import aggregate_tokens
from tests.helpers.platforms import symlink_or_skip


def invocation_record(report_count: object = 2) -> dict[str, object]:
    return {
        "event_type": "invocation_finished",
        "workflow_name": "workflow",
        "run_id": "run-1",
        "timestamp": "2026-08-04T00:00:00+00:00",
        "node_id": "node.a",
        "provider": "codex",
        "provider_usage_report_count": report_count,
        "provider_tokens": {
            "input": 10,
            "cached_input": 4,
            "output": 3,
            "reasoning": 1,
            "total": 13,
        },
    }


@pytest.mark.parametrize(
    "invalid", [None, "attempt", "target", "digest", "field", "count", "order"]
)
def test_observation_round_trip_and_rejection_preserve_usage(invalid):
    item = dict(
        kind="test",
        attempt=1,
        ordinal=1,
        targets=["test_title"],
        result="passed",
        passed=2,
        failed=0,
        errors=0,
        skipped=0,
        incomplete=False,
    )
    checks = dict(observations=[item], incomplete=False)
    if invalid == "order":
        checks["observations"].append(item)
    elif invalid:
        item.update(
            {
                "attempt": {"attempt": 2},
                "target": {"targets": ["test_title[secret]"]},
                "digest": {"target_sha256": "not-a-digest"},
                "field": {"message": "private"},
                "count": {"failed": 1},
            }[invalid]
        )
    record = invocation_record() | {"checks": checks, "attempt_count": 1}
    event = event_from_record(record)
    assert event.payload.provider_tokens["total"] == 13
    serialized = execution_event_log_record(event)
    if invalid:
        assert serialized["checks"] == {"observations": [], "incomplete": True}
    else:
        assert serialized["checks"] == {
            "observations": [item | {"target_sha256": None}],
            "incomplete": False,
        }


def test_event_reader_rejects_invalid_utf8_log(tmp_path: Path) -> None:
    log = tmp_path / "events.ndjson"
    log.write_bytes(b"\xff\xfe\n")

    assert read_event_log(log) == []


def test_event_reader_rejects_invalid_provider_role() -> None:
    assert event_from_record({**invocation_record(), "role": "unknown-role"}) is None


def test_event_reader_ignores_boolean_cost() -> None:
    event = event_from_record({**invocation_record(), "configured_cost_usd": True})

    assert event is not None
    assert event.payload.configured_cost_usd is None


@pytest.mark.parametrize("missing", ["node_id", "task_id", "provider", "role"])
def test_dashboard_rejects_incomplete_invocation_identity(missing: str) -> None:
    record = {
        **invocation_record(),
        "event_type": "invocation_started",
        "node_id": "node.a",
        "task_id": "task",
        "provider": "mock",
        "role": "executor",
    }
    record.pop(missing)
    event = event_from_record(record)
    assert event is not None
    state = build_initial_state(
        WorkflowTopology("workflow", (TopologyNode("node.a", "parallel"),)), "run-1"
    )

    with pytest.raises(ValueError, match=f"missing {missing}"):
        apply_event(state, event)

    assert state.nodes["node.a"].invocations == {}


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("workflow_name", "other", "workflow mismatch"),
        ("node_id", "unknown", "unknown node"),
    ],
)
def test_dashboard_rejects_events_for_unrelated_workflow_or_node(
    field: str, value: str, message: str
) -> None:
    record = {
        **invocation_record(),
        "role": "executor",
        "task_id": "task",
        field: value,
    }
    event = event_from_record(record)
    assert event is not None
    state = build_initial_state(
        WorkflowTopology("workflow", (TopologyNode("node.a", "parallel"),)), "run-1"
    )

    with pytest.raises(ValueError, match=message):
        apply_event(state, event)

    assert state.nodes["node.a"].invocations == {}


@pytest.mark.parametrize("report_count", [None, 0, 2])
def test_event_reader_preserves_nullable_and_zero_report_counts(
    report_count: int | None,
) -> None:
    record = invocation_record(report_count)

    event = event_from_record(record)

    assert event is not None
    assert event.payload.provider_usage_report_count == report_count


@pytest.mark.parametrize("invalid_count", [-1, False, True, "2", 0.0, 2.0, 2.5, {}])
def test_event_reader_skips_invalid_report_counts(invalid_count: object) -> None:
    assert event_from_record(invocation_record(invalid_count)) is None


def test_durable_report_counts_preserve_exact_totals_and_coverage(
    tmp_path: Path,
) -> None:
    legacy_record = invocation_record()
    legacy_record.pop("provider_usage_report_count")
    records = [legacy_record, *(invocation_record(count) for count in (None, 0, 2))]
    event_log = tmp_path / "events.ndjson"
    event_log.write_text(
        "".join(json.dumps(record) + "\n" for record in records),
        encoding="utf-8",
        newline="\n",
    )

    events = read_event_log(event_log)

    assert [event.payload.provider_usage_report_count for event in events] == [
        None,
        None,
        0,
        2,
    ]
    totals = aggregate_tokens(events)
    assert totals.provider.overall is not None
    assert totals.provider.overall.report_count == 2
    assert totals.provider.overall.input == 10
    assert totals.provider.overall.output == 3
    assert totals.provider.overall.total == 13
    node = totals.nodes[0]
    assert node.terminal_calls == 4
    assert node.missing_report_count_calls == 2
    assert node.zero_report_calls == 1
    assert node.positive_report_calls == 1
    assert node.report_count == 2


@pytest.mark.parametrize("token_count", [None, -1, 0, 2])
def test_event_reader_preserves_nullable_and_signed_token_counts(
    token_count: int | None,
) -> None:
    tokens = {"input": token_count, "output": None}
    event = event_from_record({**invocation_record(), "provider_tokens": tokens})

    assert event is not None
    assert event.payload.provider_tokens == tokens


@pytest.mark.parametrize("token_count", [False, True, 0.0, 2.0])
def test_event_reader_rejects_boolean_and_float_token_counts(
    token_count: object,
) -> None:
    event = event_from_record(
        {**invocation_record(), "provider_tokens": {"input": token_count}}
    )

    assert event is not None
    assert event.payload.provider_tokens is None


def test_event_reader_accepts_serialized_event_and_legacy_omitted_field() -> None:
    current_event = invocation_event(
        event_type=EventType.INVOCATION_FINISHED,
        workflow_name="workflow",
        run_id="run-1",
        context=ExecutionEventContext(
            workflow_name="workflow",
            run_id="run-1",
            node_id="node.a",
            provider="codex",
            role=ProviderRole.EXECUTOR,
            model="model-1",
            requested_reasoning="xhigh",
            task_id="codex_executor_0",
            audit_round_num=2,
            round_num=3,
            output_file="node.a/output.md",
            log_file="node.a/invocation.log",
            log_presentation_format="json_lines",
            log_presentation_profile="codex",
        ),
        provider_usage_report_count=0,
    )
    current_record = execution_event_log_record(current_event)
    legacy_record = invocation_record()
    legacy_record.pop("provider_usage_report_count")

    restored = event_from_line(json.dumps(current_record))
    assert restored is not None
    assert restored.context == current_event.context
    assert event_from_record(current_record).payload.provider_usage_report_count == 0
    assert event_from_record(legacy_record).payload.provider_usage_report_count is None


@pytest.mark.parametrize(
    "field",
    [
        "node_id",
        "provider",
        "role",
        "model",
        "requested_reasoning",
        "task_id",
        "output_file",
        "log_file",
        "log_presentation_format",
        "log_presentation_profile",
    ],
)
@pytest.mark.parametrize("value", [None, True, 2, {}, []])
def test_event_reader_ignores_non_string_optional_context(
    field: str, value: object
) -> None:
    event = event_from_record({**invocation_record(), field: value})

    assert event is not None
    assert getattr(event.context, field) is None


@pytest.mark.parametrize("field", ["audit_round_num", "round_num"])
@pytest.mark.parametrize(
    "value, expected", [(None, None), (0, 0), (2, 2), (True, None), ("2", None)]
)
def test_event_reader_preserves_strict_optional_rounds(
    field: str, value: object, expected: int | None
) -> None:
    event = event_from_record({**invocation_record(), field: value})

    assert event is not None
    assert getattr(event.context, field) == expected


def test_event_round_trip_omits_null_context_fields() -> None:
    context = ExecutionEventContext(
        workflow_name="workflow",
        run_id="run-1",
        node_id="node.a",
        provider="codex",
        role=ProviderRole.EXECUTOR,
        task_id="task",
    )
    event = invocation_event(EventType.INVOCATION_STARTED, "workflow", "run-1", context)
    record = execution_event_log_record(event)

    assert "requested_reasoning" not in record
    restored = event_from_record(record)
    assert restored is not None
    assert restored.context == context


def test_event_reader_keeps_existing_invalid_line_behavior(tmp_path: Path) -> None:
    event_log = tmp_path / "events.ndjson"
    event_log.write_text(
        "\n".join(
            [
                json.dumps(invocation_record()),
                "not json",
                json.dumps({"event_type": "unknown_event"}),
                json.dumps(
                    {
                        "event_type": "runtime_log",
                        "workflow_name": "workflow",
                        "run_id": "run-1",
                        "timestamp": "2026-08-04T00:00:00+00:00",
                        "level": "verbose",
                        "message": "invalid",
                        "operation": "test",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    events = read_event_log(event_log)

    assert len(events) == 1
    assert events[0].payload.provider_usage_report_count == 2


def test_event_reader_skips_blank_and_non_object_lines() -> None:
    assert event_from_line("   ") is None
    assert event_from_line("[]") is None


@pytest.mark.parametrize("raw_event_type", ["unknown_event", 1, True, {}, []])
def test_event_reader_skips_unknown_and_non_string_event_types(
    raw_event_type: object,
) -> None:
    record = invocation_record()
    record["event_type"] = raw_event_type

    assert event_from_record(record) is None


@pytest.mark.parametrize(
    "missing_field", ["event_type", "workflow_name", "run_id", "timestamp"]
)
def test_event_reader_requires_event_identity_fields(missing_field: str) -> None:
    record = invocation_record()
    record.pop(missing_field)

    assert event_from_record(record) is None


def test_event_reader_preserves_invalid_timestamp_as_epoch() -> None:
    event = event_from_record({**invocation_record(), "timestamp": "not-a-timestamp"})

    assert event is not None
    assert event.timestamp == 0.0


def test_event_reader_rejects_invalid_token_and_log_attribute_values() -> None:
    invalid_tokens = {
        **invocation_record(),
        "provider_tokens": {"input": True},
    }
    invalid_attributes = {
        "event_type": "runtime_log",
        "workflow_name": "workflow",
        "run_id": "run-1",
        "timestamp": "2026-08-04T00:00:00+00:00",
        "level": "info",
        "message": "message",
        "operation": "operation",
        "attributes": {"nested": []},
    }

    assert event_from_record(invalid_tokens) is not None
    assert event_from_record(invalid_tokens).payload.provider_tokens is None
    assert event_from_record(invalid_attributes) is not None
    assert event_from_record(invalid_attributes).payload.attributes is None


def test_event_reader_ignores_invalid_output_extraction_status() -> None:
    event = event_from_record(
        {
            **invocation_record(),
            "output_extraction_status": "invalid",
        }
    )

    assert event is not None
    assert event.payload.output_extraction_status is None


def test_event_reader_returns_empty_for_missing_or_symlinked_logs(
    tmp_path: Path,
) -> None:
    missing_path = tmp_path / "missing.ndjson"
    source_path = tmp_path / "source.ndjson"
    link_path = tmp_path / "link.ndjson"
    source_path.write_text(json.dumps(invocation_record()), encoding="utf-8")
    symlink_or_skip(link_path, source_path)

    assert read_event_log(missing_path) == []
    assert read_event_log(link_path) == []


def test_legacy_provider_tokens_remain_readable_but_are_excluded_from_exact_totals() -> (
    None
):
    legacy_event = event_from_line(json.dumps(invocation_record(None)))

    assert legacy_event is not None
    aggregates = aggregate_tokens([legacy_event]).provider

    assert aggregates.overall is None
    assert dict(legacy_event.payload.provider_tokens)["input"] == 10

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import get_args

import pytest

from crewplane.architecture.contracts import (
    SUPPORTED_PROVIDER_KIND_VALUES,
    CommandResult,
    EventType,
    InvocationContext,
    InvocationProcessEvent,
    InvocationSourceContext,
    InvocationUsage,
    InvocationWorkspaceContext,
    InvocationWorktreeContract,
    InvokerAdapterCapabilities,
    InvokerWorkspaceSupport,
    LogPresentationDescriptor,
    ProviderKind,
    ProviderTokenUsage,
    normalize_log_presentation_profile,
    validate_log_presentation_descriptor,
)
from crewplane.architecture.contracts.invocation import TOKEN_BUCKETS, TokenBucket
from crewplane.core.config import TokenPricing
from crewplane.core.workflow.keywords import ProviderRole
from crewplane.observability.events import (
    ExecutionEventContext,
    execution_event_log_record,
    invocation_event,
)
from crewplane.version import SCHEMA_VERSION


@pytest.mark.parametrize(
    "read_lines",
    [
        pytest.param(CommandResult.iter_stdout_lines, id="stdout"),
        pytest.param(CommandResult.iter_stderr_lines, id="stderr"),
    ],
)
def test_stream_selection_is_eager_and_file_reads_are_lazy(
    tmp_path: Path, read_lines: Callable[[CommandResult], Iterator[str]]
) -> None:
    path = tmp_path / "stream.log"
    result = CommandResult(0, "inline\n\n \n", "inline\n\n \n", path, path)
    inline_lines = read_lines(result)
    path.write_text("initial\n", encoding="utf-8")
    assert list(inline_lines) == ["inline", " "]

    file_lines = read_lines(result)
    path.write_text("updated\n\n \n", encoding="utf-8")
    assert list(file_lines) == ["updated", "", " "]

    removed_file_lines = read_lines(result)
    path.unlink()
    with pytest.raises(FileNotFoundError):
        list(removed_file_lines)


def test_check_capture_is_immutable_and_optional():
    from crewplane.architecture.contracts import OutputExtractionResult
    from crewplane.architecture.contracts.checks import CheckCapture, CheckObservation

    assert OutputExtractionResult("answer", "success").checks is None
    item = CheckObservation(result="failed", ordinal=1, passed=0, failed=1, skipped=0)
    capture = CheckCapture(observations=(item,))
    assert capture.at_attempt(2).observations[0].attempt == 2
    assert item.attempt == 1
    with pytest.raises(ValueError):
        item.failed = 0
    with pytest.raises(ValueError):
        CheckCapture(observations=(item, item))


def test_log_presentation_profile_normalizes_safe_unknown_profiles() -> None:
    assert (
        normalize_log_presentation_profile(" Vendor.Profile-1 ") == "vendor.profile-1"
    )


def test_provider_kind_values_preserve_serialized_contract() -> None:
    assert tuple(kind.value for kind in ProviderKind) == SUPPORTED_PROVIDER_KIND_VALUES
    assert ProviderKind.CODEX.value == "codex"


def test_provider_token_usage_adds_only_complete_counters() -> None:
    existing = ProviderTokenUsage(
        input=2,
        cached_input=3,
        output=5,
        total=7,
    )
    additional = ProviderTokenUsage(
        input=11,
        cache_write=13,
        reasoning=17,
    )

    combined = existing.add_exact(additional)

    assert combined == ProviderTokenUsage(
        input=13,
        cached_input=None,
        cache_write=None,
        output=None,
        reasoning=None,
        total=None,
    )
    assert existing.output == 5
    assert additional.output is None


@pytest.mark.parametrize(
    "profile",
    ["", " ", "bad/profile", "bad profile", "x" * 65],
)
def test_log_presentation_profile_rejects_unsafe_values(profile: str) -> None:
    with pytest.raises((TypeError, ValueError)):
        normalize_log_presentation_profile(profile)


def test_log_presentation_descriptor_accepts_mapping() -> None:
    descriptor = validate_log_presentation_descriptor(
        {"format": "json_lines", "profile": "Vendor.Custom"}
    )

    assert descriptor == LogPresentationDescriptor(
        format="json_lines",
        profile="vendor.custom",
    )


def test_log_presentation_descriptor_rejects_unknown_format() -> None:
    with pytest.raises(ValueError, match="unsupported"):
        validate_log_presentation_descriptor({"format": "yaml", "profile": "generic"})


def test_invoker_workspace_support_serializes_capability_metadata() -> None:
    support = InvokerWorkspaceSupport(
        supported=True,
        launch_mode="runtime_command_runner",
        honors_cwd=True,
        controlled_child_environment=True,
    )
    capabilities = InvokerAdapterCapabilities(workspace=support)

    assert capabilities.as_dict() == {
        "workspace": {
            "supported": True,
            "launch_mode": "runtime_command_runner",
            "honors_cwd": True,
            "controlled_child_environment": True,
        }
    }


def test_invoker_adapter_capabilities_builds_supported_workspace_metadata() -> None:
    capabilities = InvokerAdapterCapabilities.workspace_supported(
        launch_mode="mock_no_child_process",
        controlled_child_environment=False,
    )

    assert capabilities.as_dict() == {
        "workspace": {
            "supported": True,
            "launch_mode": "mock_no_child_process",
            "honors_cwd": True,
            "controlled_child_environment": False,
        }
    }


def test_invoker_workspace_support_defaults_to_unsupported() -> None:
    assert InvokerAdapterCapabilities.unsupported().as_dict() == {
        "workspace": {
            "supported": False,
            "launch_mode": None,
            "honors_cwd": False,
            "controlled_child_environment": False,
        }
    }


def test_invocation_workspace_context_records_source_identity(tmp_path) -> None:
    source = InvocationSourceContext(
        source_kind="project",
        source_node_id=None,
        source_commit="abc123",
        source_tree="def456",
        candidate_sequence=None,
    )

    workspace = InvocationWorkspaceContext(
        workspace_kind="snapshot",
        materialization="snapshot_checkout",
        logical_worktree_name="primary",
        cwd=tmp_path,
        invocation_source=source,
        worktree_contract=InvocationWorktreeContract(
            mode="blob_exact", schema_version=SCHEMA_VERSION
        ),
        candidate_commit=None,
        result_commit=None,
        writable=True,
        lineage_producer=False,
        workspace_state_path=None,
        child_environment_required=False,
        child_environment_applied=None,
    )

    assert workspace.cwd == tmp_path
    assert workspace.invocation_source.source_kind == "project"
    assert workspace.worktree_contract.mode == "blob_exact"


def test_invocation_context_preserves_existing_positional_contract() -> None:
    context = InvocationContext("node", "task", "codex", "executor", 2, 3, True)

    assert context.audit_round_num == 2
    assert context.round_num == 3
    assert context.findings_enabled is True
    assert context.requested_reasoning is None
    assert context.attempt_num == 1
    assert context.process_event_sink is None


@pytest.mark.parametrize("attempt_num", [0, -1, True, False, "1", 1.5])
def test_invocation_context_rejects_invalid_attempt_numbers(
    attempt_num: object,
) -> None:
    with pytest.raises(ValueError, match="attempt number"):
        InvocationContext(
            node_id="node",
            task_id="task",
            provider="codex",
            role="executor",
            attempt_num=attempt_num,  # type: ignore[arg-type]
        )


def test_invocation_process_event_records_one_based_attempt_and_exit() -> None:
    event = InvocationProcessEvent(
        attempt=2,
        pid=123,
        process_group_id=123,
        status="exited",
        returncode=-15,
    )

    assert event.attempt == 2
    assert event.returncode == -15


@pytest.mark.parametrize(
    ("event_kwargs", "message"),
    [
        ({"attempt": 0}, "attempt"),
        ({"attempt": True}, "attempt"),
        ({"pid": 0}, "pid"),
        ({"pid": 1.5}, "pid"),
        ({"process_group_id": 0}, "group id"),
        ({"process_group_id": True}, "group id"),
        ({"status": "running"}, "unsupported"),
        ({"status": 1}, "unsupported"),
        ({"returncode": True}, "return code"),
        ({"returncode": 1.5}, "return code"),
        ({"status": "started", "returncode": 0}, "cannot have"),
        ({"status": "exited", "returncode": None}, "requires"),
    ],
)
def test_invocation_process_event_rejects_invalid_state(
    event_kwargs: dict[str, object],
    message: str,
) -> None:
    values: dict[str, object] = {
        "attempt": 1,
        "pid": 123,
        "process_group_id": None,
        "status": "started",
        "returncode": None,
    }
    values.update(event_kwargs)

    with pytest.raises(ValueError, match=message):
        InvocationProcessEvent(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize("report_count", [None, 0, 3])
def test_invocation_usage_serializes_provider_report_count(
    report_count: int | None,
) -> None:
    usage = InvocationUsage(
        attempt_count=1,
        cli_captured=True,
        output_extraction_status="success",
        provider_usage_status="none",
        provider_usage_report_count=report_count,
        provider_tokens={},
        visible_estimate_tokens=None,
        visible_estimate_method=None,
        visible_estimate_is_lower_bound=False,
        configured_cost_usd=None,
        invocation_cost_confidence="none",
        usage_parse_error=None,
    )

    assert usage.as_event_fields()["provider_usage_report_count"] == report_count


@pytest.mark.parametrize("report_count", [-1, False, True, "1", 0.0, 1.0, 1.5])
def test_invocation_usage_rejects_invalid_provider_report_count(
    report_count: object,
) -> None:
    with pytest.raises(
        ValueError,
        match="^provider_usage_report_count must be a non-negative integer$",
    ):
        InvocationUsage(
            attempt_count=1,
            cli_captured=True,
            output_extraction_status="success",
            provider_usage_status="none",
            provider_usage_report_count=report_count,  # type: ignore[arg-type]
            provider_tokens={},
            visible_estimate_tokens=None,
            visible_estimate_method=None,
            visible_estimate_is_lower_bound=False,
            configured_cost_usd=None,
            invocation_cost_confidence="none",
            usage_parse_error=None,
        )


def test_invocation_usage_preserves_existing_keyword_contract() -> None:
    usage = InvocationUsage(
        attempt_count=1,
        cli_captured=True,
        output_extraction_status="success",
        provider_usage_status="none",
        provider_tokens={},
        visible_estimate_tokens=None,
        visible_estimate_method=None,
        visible_estimate_is_lower_bound=False,
        configured_cost_usd=None,
        invocation_cost_confidence="none",
        usage_parse_error=None,
    )

    assert usage.provider_usage_report_count is None


@pytest.mark.parametrize("report_count", [None, 0, 3])
def test_invocation_event_serializes_nullable_provider_report_count(
    report_count: int | None,
) -> None:
    event = invocation_event(
        event_type=EventType.INVOCATION_FINISHED,
        workflow_name="workflow",
        run_id="run-1",
        context=ExecutionEventContext(
            workflow_name="workflow",
            run_id="run-1",
            node_id="node.a",
            provider="codex",
            role=ProviderRole.EXECUTOR,
            task_id="codex_executor_0",
        ),
        provider_usage_report_count=report_count,
    )

    record = execution_event_log_record(event)
    if report_count is None:
        assert "provider_usage_report_count" not in record
    else:
        assert record["provider_usage_report_count"] == report_count


def test_token_bucket_order_matches_serialized_and_priced_fields() -> None:
    expected = ("input", "cached_input", "cache_write", "output", "reasoning", "total")
    assert expected == TOKEN_BUCKETS
    assert get_args(TokenBucket) == expected
    assert tuple(ProviderTokenUsage().as_dict()) == expected
    assert tuple(TokenPricing().as_dict()) == expected
    for bucket in expected:
        assert TokenPricing(**{bucket: 0}).configured_buckets() == (bucket,)


@pytest.mark.parametrize("bucket", TOKEN_BUCKETS)
@pytest.mark.parametrize("value", [None, 0, 7])
def test_token_mappings_preserve_values_types_and_mutation_independence(
    bucket, value
) -> None:
    usage = ProviderTokenUsage(**{bucket: value})
    pricing = TokenPricing(**{bucket: value})
    expected = {
        "input": None,
        "cached_input": None,
        "cache_write": None,
        "output": None,
        "reasoning": None,
        "total": None,
    }
    expected[bucket] = value

    for model, value_type in ((usage, int), (pricing, float)):
        mapping = model.as_dict()
        assert mapping == expected
        if value is not None:
            assert type(mapping[bucket]) is value_type
        mapping[bucket] = 99
        mapping["extra"] = 0
        del mapping[next(key for key in TOKEN_BUCKETS if key != bucket)]

        assert getattr(model, bucket) == value
        assert model.as_dict() == expected
        assert tuple(model.as_dict()) == TOKEN_BUCKETS


@pytest.mark.parametrize("field", ["attempt", "pid", "process_group_id"])
@pytest.mark.parametrize("value", [True, False, "1", 1.5, 0, -1])
def test_process_event_requires_positive_integer_identity(field, value) -> None:
    values = {"attempt": 1, "pid": 123, "process_group_id": None, "status": "started"}
    values[field] = value
    with pytest.raises(ValueError, match="positive integer"):
        InvocationProcessEvent(**values)


@pytest.mark.parametrize("returncode", [True, False, "0", 0.0])
def test_process_exit_rejects_non_integer_returncode(returncode) -> None:
    with pytest.raises(ValueError, match="return code"):
        InvocationProcessEvent(1, 123, None, "exited", returncode)


@pytest.mark.parametrize("returncode", [0, -15])
def test_process_exit_preserves_integer_returncode(returncode) -> None:
    event = InvocationProcessEvent(1, 123, None, "exited", returncode)
    assert event.returncode == returncode
    assert event.process_group_id is None


def test_ephemeral_plan_callbacks_do_not_extend_persisted_preflight() -> None:
    from dataclasses import fields

    from crewplane.architecture.contracts import InvocationPlan
    from crewplane.core.preflight.models import PreflightExecutionPlan

    names = {field.name for field in fields(InvocationPlan)}
    assert {"quota_classifier", "failure_classifier"} <= names
    assert names.isdisjoint(
        {
            "quota_parser",
            "failure_profile",
            "structured_output_mode",
            "log_provider_kind",
        }
    )
    assert not any(
        "classifier" in name or "callback" in name
        for name in PreflightExecutionPlan.model_fields
    )


@pytest.mark.parametrize("field", ["attempt", "pid", "process_group_id"])
@pytest.mark.parametrize("value", [None, 1, 2])
def test_process_event_preserves_optional_and_positive_identity(field, value) -> None:
    values = {"attempt": 1, "pid": 123, "process_group_id": None, "status": "started"}
    values[field] = value
    if value is None and field != "process_group_id":
        with pytest.raises(ValueError, match=f"{field} must be a positive integer"):
            InvocationProcessEvent(**values)
    else:
        assert getattr(InvocationProcessEvent(**values), field) == value


@pytest.mark.parametrize("value", [None, True, False, -1, 0, 1.0, "1"])
def test_invocation_context_rejects_invalid_attempt_number(value) -> None:
    with pytest.raises(
        ValueError, match="^invocation attempt number must be a positive integer$"
    ):
        InvocationContext(
            "node", "task", "codex", ProviderRole.EXECUTOR, attempt_num=value
        )


@pytest.mark.parametrize("value", [1, 2])
def test_invocation_context_preserves_positive_attempt_number(value: int) -> None:
    context = InvocationContext(
        "node", "task", "codex", ProviderRole.EXECUTOR, attempt_num=value
    )
    assert context.attempt_num == value

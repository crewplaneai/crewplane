"""Publishable frozen recall receipts and protected historical agreement checks."""

from __future__ import annotations

import json
from collections.abc import Iterator
from io import BytesIO
from pathlib import Path

from crewplane.architecture.safe_file_reads import read_contained_bytes
from crewplane.artifacts.naming import build_run_key_name, preflight_plan_relative_path
from crewplane.core.memory.policy import within_compilation_deadline
from crewplane.core.memory.selection import MemorySelection
from crewplane.core.preflight.models import (
    PreflightCompilationPreview,
    PreflightExecutionPlan,
)
from crewplane.core.preflight.serialization import (
    JsonSizeLimitExceeded,
    pretty_sorted_json_bytes,
    pretty_sorted_json_chunks,
)
from crewplane.version import SCHEMA_VERSION

MEMORY_PARENT_ARTIFACT_MAX_BYTES = 16 * 1024 * 1024
RECALL_WORKFLOW_NAME = "Project Memory Recall"
RECALL_RUN_PREFIX = build_run_key_name(RECALL_WORKFLOW_NAME, "")


class MemoryExecutionPlanSizeError(ValueError):
    def __init__(self) -> None:
        super().__init__(
            f"Memory-enabled execution plan exceeds the {MEMORY_PARENT_ARTIFACT_MAX_BYTES}-byte "
            "limit for retained execution plans. Reduce the workflow or recalled memory."
        )


def read_memory_execution_plan(run_dir: Path) -> PreflightExecutionPlan:
    return PreflightExecutionPlan.model_validate_json(
        read_contained_bytes(
            run_dir,
            preflight_plan_relative_path().as_posix(),
            MEMORY_PARENT_ARTIFACT_MAX_BYTES,
        )
    )


def frozen_memory_selections(
    plan: PreflightExecutionPlan | PreflightCompilationPreview,
) -> list[MemorySelection]:
    generated = {node.id for node in plan.nodes if node.expansion is not None}
    return [
        *(
            selection
            for selection in plan.memory_selections
            if selection.node_id not in generated
        ),
        *(
            selection
            for template in plan.foreach_templates
            for selection in template.memory_selections
        ),
    ]


def execution_plan_bytes(plan: PreflightExecutionPlan) -> bytes:
    if not frozen_memory_selections(plan):
        return pretty_sorted_json_bytes(plan)
    with BytesIO() as buffer:
        buffer.writelines(_bounded_memory_plan_chunks(plan))
        return buffer.getvalue()


def memory_execution_plan_size(
    plan: PreflightExecutionPlan,
    max_size_reduction: int = 0,
    deadline: float | None = None,
) -> int:
    chunks = _bounded_memory_plan_chunks(plan, max_size_reduction)
    return sum(map(len, within_compilation_deadline(chunks, deadline)))


def _bounded_memory_plan_chunks(
    plan: PreflightExecutionPlan, max_size_reduction: int = 0
) -> Iterator[bytes]:
    try:
        yield from pretty_sorted_json_chunks(
            plan, MEMORY_PARENT_ARTIFACT_MAX_BYTES + max_size_reduction
        )
    except JsonSizeLimitExceeded as exc:
        raise MemoryExecutionPlanSizeError from exc


def validate_memory_plan_size(size: int) -> None:
    if size > MEMORY_PARENT_ARTIFACT_MAX_BYTES:
        raise MemoryExecutionPlanSizeError


def memory_selection_receipt(plan: PreflightExecutionPlan) -> dict[str, object]:
    return {
        "schema_version": SCHEMA_VERSION,
        "workflow_signature": plan.workflow_signature,
        "memory_recall_completed": plan.memory_recall_completed,
        "selections": [
            selection.model_dump(mode="json")
            for selection in frozen_memory_selections(plan)
        ],
    }


def validate_memory_selection_receipt(
    plan: PreflightExecutionPlan, run_dir: Path
) -> None:
    if not frozen_memory_selections(plan):
        return
    receipt = json.loads(
        read_contained_bytes(run_dir, "preflight/memory-selection.json")
    )
    if (
        type(receipt) is not dict
        or type(receipt.get("memory_recall_completed")) is not bool
        or pretty_sorted_json_bytes(receipt)
        != pretty_sorted_json_bytes(memory_selection_receipt(plan))
    ):
        raise ValueError(
            "Memory selection receipt disagrees with its frozen execution plan."
        )


def validate_historical_memory_selection(
    plan: PreflightExecutionPlan, run_dir: Path
) -> None:
    selections = frozen_memory_selections(plan)
    if not selections:
        return
    historical = read_memory_execution_plan(run_dir)
    validate_memory_selection_receipt(historical, run_dir)
    if (
        historical.memory_recall_completed != plan.memory_recall_completed
        or historical.workflow_signature != plan.workflow_signature
        or [
            selection.semantic_payload()
            for selection in frozen_memory_selections(historical)
        ]
        != [selection.semantic_payload() for selection in selections]
    ):
        raise ValueError(
            "Historical memory selections do not match the current execution identity."
        )

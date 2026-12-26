"""Verify a packaged memory workflow and its exact retained inputs and output."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from crewplane.architecture.contracts import NodeArtifactRequest
from crewplane.architecture.safe_file_reads import read_contained_bytes
from crewplane.artifacts.memory.evidence import read_matching_node_state
from crewplane.artifacts.memory.outcomes import STRUCTURED_LIMIT_BYTES
from crewplane.artifacts.memory.work import SOURCE_BYTE_LIMIT
from crewplane.artifacts.naming import validate_run_key_name
from crewplane.artifacts.verification import read_verified_node_artifact
from crewplane.core.execution_state import RunManifest
from crewplane.core.preflight.models import PreflightExecutionPlan
from crewplane.core.preflight.plan_signatures import (
    effective_runtime_config_signature_for_plan,
)
from crewplane.core.preflight.runtime_config import RuntimeConfigSnapshot
from crewplane.core.preflight.serialization import (
    canonical_json_bytes,
    pretty_sorted_json_bytes,
)
from crewplane.core.workflow.keywords import ProviderRole
from crewplane.runtime.execution.runtime_context import (
    agent_config_signature_from_plan,
    invoker_config_signature_from_plan,
)

if TYPE_CHECKING:
    from pathlib import Path

    from crewplane.core.preflight.compiled_records import PreflightExecutionNode
    from crewplane.core.preflight.models import PreflightCompilationPreview
    from crewplane.core.preflight.source import PreflightWorkflowSource


@dataclass(frozen=True)
class MemoryChild:
    """Expected dispatch for a memory extraction or recall child.

    Recall can verify a retained run against a fresh compilation preview.
    Newly executed children supply their execution plan.
    """

    node_id: str
    provider: str
    compiled: PreflightCompilationPreview | PreflightExecutionPlan
    variables: dict[str, str]
    workflow_identity: str
    source: PreflightWorkflowSource
    project_root: Path


def verified_child_output(
    state_dir: Path,
    key: str,
    run_id: str,
    expected: MemoryChild,
) -> str:
    """Bind one successful, memory-disabled child to the exact dispatched inputs."""
    key = validate_run_key_name(key)
    stages = state_dir / "execution-stages" / key
    results = state_dir / "execution-results" / key
    plan, node = _verified_child_plan(stages, key, run_id, expected)
    state = read_matching_node_state(plan, node, stages, expected.workflow_identity)
    if state.resume_origin is not None or state.workspace is not None:
        raise ValueError("Retained memory child must be fresh and workspace-free.")
    return read_verified_node_artifact(
        state,
        results,
        NodeArtifactRequest(expected.node_id, node.artifact_contract),
        "output",
        SOURCE_BYTE_LIMIT,
    ).payload.decode("utf-8")


def _verified_child_plan(
    stages: Path, key: str, run_id: str, expected: MemoryChild
) -> tuple[PreflightExecutionPlan, PreflightExecutionNode]:
    manifest = RunManifest.model_validate_json(
        read_contained_bytes(stages, "manifests/run.json", SOURCE_BYTE_LIMIT)
    )
    compiled = expected.compiled
    plan, node = _read_child_plan(stages, manifest, compiled)
    if not (
        _is_fresh_success(manifest, plan, run_id)
        and _matches_workflow_source(manifest, plan, expected)
        and _matches_runtime_snapshot(manifest, plan, compiled)
        and _matches_workflow_identity(manifest, plan, key, expected)
        and _matches_child_node(plan, node, expected)
    ):
        raise ValueError(
            "Retained memory child does not match the successful dispatched workflow."
        )
    _verify_provider_config(plan, node, compiled)
    _verify_variables(plan, expected)
    return plan, node


def _read_child_plan(
    stages: Path,
    manifest: RunManifest,
    compiled: PreflightCompilationPreview | PreflightExecutionPlan,
) -> tuple[PreflightExecutionPlan, PreflightExecutionNode]:
    (node,) = compiled.nodes
    # The render plans and token catalog each store the dispatched variables.
    # Allow one structured record for the remaining single-node plan metadata.
    plan_limit = STRUCTURED_LIMIT_BYTES + len(
        pretty_sorted_json_bytes(
            {
                "nodes": [node],
                "render_plans": compiled.render_plans,
                "runtime_config_snapshot": manifest.runtime_config_snapshot,
                "token_catalog": compiled.token_catalog,
            }
        )
    )
    plan = PreflightExecutionPlan.model_validate_json(
        read_contained_bytes(stages, "preflight/execution-plan.json", plan_limit)
    )
    return plan, node


def _is_fresh_success(
    manifest: RunManifest, plan: PreflightExecutionPlan, run_id: str
) -> bool:
    return (
        plan.run_id == run_id
        and manifest.run_id == run_id
        and manifest.status == "succeeded"
        and not manifest.resumed_nodes
        and not manifest.resumed_review_checkpoints
        and manifest.workspace is None
    )


def _matches_workflow_source(
    manifest: RunManifest, plan: PreflightExecutionPlan, expected: MemoryChild
) -> bool:
    compiled = expected.compiled
    return (
        plan.project_root == expected.project_root.as_posix()
        and plan.static_resources == compiled.static_resources
        and plan.value_fingerprints == compiled.value_fingerprints
        and plan.workspace_source == compiled.workspace_source
        and manifest.workflow_identity == expected.workflow_identity
        and manifest.referenced_workflows
        == expected.source.referenced_workflow_payloads()
        and canonical_json_bytes(manifest.composed_workflow)
        == canonical_json_bytes(expected.source.composed_workflow)
        and manifest.workflow_name == plan.workflow_name
        and manifest.plan_schema_version == plan.plan_schema_version
    )


def _matches_runtime_snapshot(
    manifest: RunManifest,
    plan: PreflightExecutionPlan,
    compiled: PreflightCompilationPreview | PreflightExecutionPlan,
) -> bool:
    return (
        canonical_json_bytes(manifest.runtime_config_snapshot)
        == canonical_json_bytes(plan.runtime_config_snapshot)
        and manifest.effective_runtime_config_signature
        == plan.effective_runtime_config_signature
        and plan.effective_runtime_config_signature
        == compiled.effective_runtime_config_signature
        and plan.runtime_config_snapshot.get("effective_runtime_config_signature")
        == compiled.effective_runtime_config_signature
    )


def _matches_workflow_identity(
    manifest: RunManifest, plan: PreflightExecutionPlan, key: str, expected: MemoryChild
) -> bool:
    return (
        manifest.workflow_signature == expected.compiled.workflow_signature
        and plan.workflow_signature == expected.compiled.workflow_signature
        and manifest.run_key_name == key
        and plan.run_key_name == key
        and plan.workflow_name == expected.source.workflow.name
    )


def _matches_child_node(
    plan: PreflightExecutionPlan, node: PreflightExecutionNode, expected: MemoryChild
) -> bool:
    return (
        canonical_json_bytes(plan.nodes)
        == canonical_json_bytes(expected.compiled.nodes)
        and node.id == expected.node_id
        and node.mode == "parallel"
        and not node.memory
        and plan.default_memory_extractor is None
        and plan.memory_recall_completed
        and not plan.foreach_templates
        and [(p.provider, p.role) for p in node.provider_records]
        == [(expected.provider, ProviderRole.EXECUTOR)]
    )


def _verify_provider_config(
    plan: PreflightExecutionPlan,
    node: PreflightExecutionNode,
    compiled: PreflightCompilationPreview | PreflightExecutionPlan,
) -> None:
    snapshot = RuntimeConfigSnapshot.model_validate(
        plan.runtime_config_snapshot, strict=True
    )
    provider = node.provider_records[0]
    if (
        effective_runtime_config_signature_for_plan(snapshot, compiled.nodes)
        != compiled.effective_runtime_config_signature
        or agent_config_signature_from_plan(
            plan, provider.agent_config_key, provider.model
        )
        != provider.agent_config_signature
        or invoker_config_signature_from_plan(plan) != provider.invoker_config_signature
    ):
        raise ValueError(
            "Retained runtime configuration differs from the dispatched provider."
        )


def _verify_variables(plan: PreflightExecutionPlan, expected: MemoryChild) -> None:
    variables = _static_variables(plan)
    if (
        plan.render_plans != expected.compiled.render_plans
        or plan.token_catalog != expected.compiled.token_catalog
        or len(variables) != len(expected.variables)
        or any(role != ProviderRole.EXECUTOR for role, _, _ in variables)
        or {key: value for _, key, value in variables} != expected.variables
    ):
        raise ValueError("Retained memory input differs from the dispatched variables.")


def _static_variables(
    plan: PreflightExecutionPlan,
) -> list[tuple[ProviderRole, str | None, str | None]]:
    streams = (stream for render in plan.render_plans for stream in render.streams)
    return [
        (stream.target_role, fragment.key, fragment.value_stored)
        for stream in streams
        for fragment in stream.fragments
        if fragment.kind == "static_var"
    ]

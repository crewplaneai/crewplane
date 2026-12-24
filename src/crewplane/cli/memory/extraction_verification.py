"""Verify a packaged memory workflow and its exact retained inputs and output."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from crewplane.architecture.contracts import NodeArtifactRequest
from crewplane.architecture.safe_file_reads import read_contained_bytes
from crewplane.artifacts.memory.evidence import read_matching_node_state
from crewplane.artifacts.memory.outcomes import STRUCTURED_LIMIT_BYTES
from crewplane.artifacts.memory.work import SOURCE_BYTE_LIMIT
from crewplane.artifacts.naming import validate_run_key_name
from crewplane.artifacts.verification import read_verified_node_artifact
from crewplane.core.execution_state import RunManifest
from crewplane.core.preflight.models import (
    PreflightCompilationPreview,
    PreflightExecutionPlan,
)
from crewplane.core.preflight.plan_signatures import (
    effective_runtime_config_signature_for_plan,
)
from crewplane.core.preflight.runtime_config import RuntimeConfigSnapshot
from crewplane.core.preflight.serialization import (
    canonical_json_bytes,
    pretty_sorted_json_bytes,
)
from crewplane.core.preflight.source import PreflightWorkflowSource
from crewplane.runtime.execution.runtime_context import (
    agent_config_signature_from_plan,
    invoker_config_signature_from_plan,
)


@dataclass(frozen=True)
class MemoryChild:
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
    manifest = RunManifest.model_validate_json(
        read_contained_bytes(stages, "manifests/run.json", SOURCE_BYTE_LIMIT)
    )
    compiled = expected.compiled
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
    if (
        plan.run_id != run_id
        or manifest.run_id != run_id
        or manifest.status != "succeeded"
        or manifest.resumed_nodes
        or manifest.resumed_review_checkpoints
        or manifest.workspace is not None
        or plan.project_root != expected.project_root.as_posix()
        or plan.static_resources != compiled.static_resources
        or plan.value_fingerprints != compiled.value_fingerprints
        or plan.workspace_source != compiled.workspace_source
        or manifest.workflow_identity != expected.workflow_identity
        or manifest.referenced_workflows
        != expected.source.referenced_workflow_payloads()
        or canonical_json_bytes(manifest.composed_workflow)
        != canonical_json_bytes(expected.source.composed_workflow)
        or manifest.workflow_name != plan.workflow_name
        or manifest.plan_schema_version != plan.plan_schema_version
        or canonical_json_bytes(manifest.runtime_config_snapshot)
        != canonical_json_bytes(plan.runtime_config_snapshot)
        or manifest.effective_runtime_config_signature
        != plan.effective_runtime_config_signature
        or plan.effective_runtime_config_signature
        != compiled.effective_runtime_config_signature
        or plan.runtime_config_snapshot.get("effective_runtime_config_signature")
        != compiled.effective_runtime_config_signature
        or manifest.workflow_signature != compiled.workflow_signature
        or plan.workflow_signature != compiled.workflow_signature
        or manifest.run_key_name != key
        or plan.run_key_name != key
        or plan.workflow_name != expected.source.workflow.name
        or canonical_json_bytes(plan.nodes) != canonical_json_bytes(compiled.nodes)
        or node.id != expected.node_id
        or node.mode != "parallel"
        or node.memory
        or plan.default_memory_extractor is not None
        or not plan.memory_recall_completed
        or plan.foreach_templates
        or [(p.provider, p.role) for p in node.provider_records]
        != [(expected.provider, "executor")]
    ):
        raise ValueError(
            "Retained memory child does not match the successful dispatched workflow."
        )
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
    variables = [
        (stream.target_role, fragment.key, fragment.value_stored)
        for render in plan.render_plans
        for stream in render.streams
        for fragment in stream.fragments
        if fragment.kind == "static_var"
    ]
    if (
        plan.render_plans != compiled.render_plans
        or plan.token_catalog != compiled.token_catalog
        or len(variables) != len(expected.variables)
        or any(role != "executor" for role, _, _ in variables)
        or {key: value for _, key, value in variables} != expected.variables
    ):
        raise ValueError("Retained memory input differs from the dispatched variables.")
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

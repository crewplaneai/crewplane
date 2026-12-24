from __future__ import annotations

from crewplane.architecture.contracts import JsonObject, JsonValue
from crewplane.core.memory.selection import MemorySelection
from crewplane.core.workflow.models import WorkflowNode

from .compile_state import PreflightCompileOptions
from .compiled_records import (
    DependencyEdge,
    PreflightExecutionNode,
    RenderPlan,
    StaticResource,
    TokenCatalogEntry,
    WorkspaceFileLocator,
)
from .models import WorkspaceSourceSnapshot
from .runtime_config import (
    RuntimeConfigSnapshot,
    runtime_config_signature,
    workspace_signature_payload,
)
from .serialization import to_json_safe
from .signatures import signature_for_payload
from .source import PreflightWorkflowSource

EXECUTION_SEMANTICS_REVISION = 1

SOURCE_LOCATION_METADATA_FIELDS = frozenset({"source_span"})


def workflow_signature(
    source: PreflightWorkflowSource,
    options: PreflightCompileOptions,
    runtime_snapshot: RuntimeConfigSnapshot,
    render_plans: list[RenderPlan],
    static_resources: list[StaticResource],
    workspace_file_locators: list[WorkspaceFileLocator],
    token_catalog: list[TokenCatalogEntry],
    dependency_graph: list[DependencyEdge],
    nodes: list[PreflightExecutionNode],
    value_fingerprints: list[dict[str, str]],
    memory_selections: list[MemorySelection] | None = None,
    memory_recall_completed: bool = True,
) -> str:
    workflow = source.workflow
    semantic_workflow = semantic_workflow_payload(source.composed_workflow)
    memory_payload = (
        {
            "memory_recall_completed": memory_recall_completed,
            "memory_selections": [
                selection.semantic_payload() for selection in memory_selections
            ],
        }
        if memory_selections
        else {}
    )
    return signature_for_payload(
        {
            "execution_semantics_revision": EXECUTION_SEMANTICS_REVISION,
            "composed_workflow": semantic_workflow,
            "dependency_graph": dependency_graph,
            "effective_runtime_config_signature": runtime_snapshot.effective_runtime_config_signature,
            "nodes": semantic_node_payloads(nodes),
            "project_root": options.project_root.resolve().as_posix(),
            "referenced_workflows": semantic_referenced_workflows(source),
            "render_plans": semantic_source_location_payload(render_plans),
            "static_resources": semantic_source_location_payload(static_resources),
            "token_catalog": semantic_source_location_payload(token_catalog),
            "value_fingerprints": value_fingerprints,
            "workspace_file_locators": semantic_source_location_payload(
                workspace_file_locators
            ),
            "workspace_source": workspace_source_signature_payload(
                options.workspace_source_snapshot
            ),
            "workflow_semantic_sha256": signature_for_payload(semantic_workflow),
            "workflow_name": workflow.name,
            **memory_payload,
        }
    )


def effective_runtime_config_signature_for_plan(
    runtime_snapshot: RuntimeConfigSnapshot,
    nodes: list[PreflightExecutionNode],
) -> str:
    return runtime_config_signature(
        runtime_snapshot,
        semantic_workspace_runtime_payload(runtime_snapshot, nodes),
        nodes,
    )


def semantic_workspace_runtime_payload(
    runtime_snapshot: RuntimeConfigSnapshot,
    nodes: list[PreflightExecutionNode],
) -> JsonObject:
    policies = [
        node.workspace_policy
        for node in nodes
        if node.workspace_policy is not None and node.workspace_policy.enabled
    ]
    if not policies:
        return {"enabled": False}

    payload = workspace_signature_payload(runtime_snapshot.workspace)
    if any(policy.setup is not None and policy.setup.commands for policy in policies):
        payload["setup_timeout_seconds"] = (
            runtime_snapshot.workspace.setup_timeout_seconds
        )
    return payload


def template_hash(node: WorkflowNode) -> str:
    normalized_segments = [
        segment.content.replace("\r\n", "\n").replace("\r", "\n")
        for segment in node.prompt_segments
    ]
    return signature_for_payload({"segments": normalized_segments})


def workspace_source_signature_payload(
    snapshot: WorkspaceSourceSnapshot | None,
) -> JsonObject | None:
    if snapshot is None:
        return None
    return {
        "clean_start": snapshot.clean_start,
        "object_format": snapshot.object_format,
        "project_root_relative_path": snapshot.project_root_relative_path,
        "repository_id": snapshot.repository_id,
        "run_base_commit": snapshot.run_base_commit,
        "source_tree": snapshot.source_tree,
        "worktree_contract": snapshot.worktree_contract.model_dump(mode="json"),
    }


def semantic_referenced_workflows(
    source: PreflightWorkflowSource,
) -> list[JsonObject]:
    return [{"path": record.path.as_posix()} for record in source.referenced_workflows]


def semantic_workflow_payload(payload: object) -> JsonValue:
    semantic_payload = to_json_safe(payload)
    if not isinstance(semantic_payload, dict):
        return semantic_payload

    semantic_payload = dict(semantic_payload)
    semantic_payload.pop("repeat_force_run_count", None)
    semantic_payload.pop("memory", None)
    nodes = semantic_payload.get("nodes")
    if isinstance(nodes, list):
        normalized_nodes: list[JsonValue] = []
        for node in nodes:
            if isinstance(node, dict):
                normalized_node = dict(node)
                if node.get("review_starts_with") == "executor":
                    normalized_node.pop("review_starts_with", None)
                if not node.get("memory"):
                    normalized_node.pop("memory", None)
                normalized_nodes.append(normalized_node)
            else:
                normalized_nodes.append(node)
        semantic_payload = dict(semantic_payload)
        semantic_payload["nodes"] = normalized_nodes

    worktrees = semantic_payload.get("worktrees")
    if not isinstance(worktrees, dict):
        return semantic_payload

    semantic_payload = dict(semantic_payload)
    semantic_payload["worktrees"] = {
        name: semantic_worktree_declaration(declaration)
        for name, declaration in worktrees.items()
    }
    return semantic_payload


def semantic_worktree_declaration(declaration: object) -> JsonValue:
    payload = to_json_safe(declaration)
    if not isinstance(payload, dict):
        return payload
    return {
        key: value
        for key, value in payload.items()
        if key not in {"branch_name", "create_branch"}
    }


def semantic_node_payloads(
    nodes: list[PreflightExecutionNode],
) -> list[JsonValue]:
    return [semantic_node_payload(node) for node in nodes]


def semantic_node_payload(node: PreflightExecutionNode) -> JsonValue:
    payload = semantic_source_location_payload(node)
    if not isinstance(payload, dict):
        return payload
    if not node.memory:
        payload.pop("memory", None)
    payload = semantic_execution_policy_payload(payload)
    return semantic_workspace_policy_payload(payload)


def semantic_execution_policy_payload(
    payload: JsonObject,
) -> JsonObject:
    execution_policy = payload.get("execution_policy")
    if not isinstance(execution_policy, dict):
        return payload
    if execution_policy.get("review_starts_with") != "executor":
        return payload
    normalized_policy = dict(execution_policy)
    normalized_policy.pop("review_starts_with", None)
    return {**payload, "execution_policy": normalized_policy}


def semantic_workspace_policy_payload(payload: JsonObject) -> JsonObject:
    workspace_policy = payload.get("workspace_policy")
    if not isinstance(workspace_policy, dict):
        return payload
    normalized_policy = dict(workspace_policy)
    normalized_policy.pop("branch_export", None)
    return {**payload, "workspace_policy": normalized_policy}


def semantic_source_location_payload(payload: object) -> JsonValue:
    return _without_source_location_metadata(to_json_safe(payload))


def _without_source_location_metadata(payload: JsonValue) -> JsonValue:
    if isinstance(payload, dict):
        return {
            key: _without_source_location_metadata(value)
            for key, value in payload.items()
            if key not in SOURCE_LOCATION_METADATA_FIELDS
        }
    if isinstance(payload, list):
        return [_without_source_location_metadata(value) for value in payload]
    return payload

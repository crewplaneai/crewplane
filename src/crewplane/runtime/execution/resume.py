from __future__ import annotations

from datetime import datetime
from pathlib import Path

from crewplane.architecture.contracts import EventType, LogLevel
from crewplane.architecture.contracts.artifacts import QuoteSpans
from crewplane.architecture.ports import ArtifactStorePort
from crewplane.architecture.ports.artifacts import StageFinalizeResult
from crewplane.artifacts.memory.outputs import retain_memory_outputs
from crewplane.artifacts.workspace.node_state import (
    build_node_workspace_descriptor,
)
from crewplane.core.execution_state import (
    RUN_STATE_SCHEMA_VERSION,
    ArtifactDescriptor,
    ArtifactKind,
    NodeState,
    ResumeOrigin,
)
from crewplane.core.file_hashing import ContentSignature, file_size_and_sha256
from crewplane.core.preflight.compiled_records import PreflightExecutionNode
from crewplane.core.preflight.models import PreflightExecutionPlan

from .common import (
    ExecutionTelemetry,
    RuntimeEventContext,
    emit_runtime_log,
    emit_workflow_event,
)


def write_successful_node_state(
    node: PreflightExecutionNode,
    plan: PreflightExecutionPlan,
    output: ArtifactStorePort,
    workflow_identity: str,
    finalize_result: StageFinalizeResult,
    resume_origin: ResumeOrigin | None = None,
    invocations: dict[Path, ContentSignature] | None = None,
) -> Path:
    state = NodeState(
        run_state_schema_version=RUN_STATE_SCHEMA_VERSION,
        plan_schema_version=plan.plan_schema_version,
        workflow_identity=workflow_identity,
        workflow_name=plan.workflow_name,
        workflow_signature=plan.workflow_signature,
        run_id=output.run_id,
        run_key_name=output.run_key_name,
        node_id=node.id,
        expansion=node.expansion,
        completed_at=datetime.now().isoformat(),
        artifacts=_descriptors_for_result(output, finalize_result, node.memory),
        generated_files=_generated_file_descriptors(output, finalize_result),
        workspace=build_node_workspace_descriptor(node, plan, output),
        resume_origin=resume_origin,
    )
    if node.memory:
        retain_memory_outputs(
            state,
            node,
            output.stages_dir,
            finalize_result.included_outputs,
            invocations or {},
        )
    return output.write_node_success_state(state)


def emit_resumed_node_events(
    node_id: str,
    telemetry: ExecutionTelemetry | None,
) -> None:
    emit_workflow_event(telemetry, EventType.NODE_STARTED, node_id=node_id)
    emit_runtime_log(
        telemetry,
        level=LogLevel.INFO,
        message=f"Node '{node_id}' resumed from validated artifacts.",
        operation="node_resumed",
        context=RuntimeEventContext(node_id=node_id),
    )
    emit_workflow_event(telemetry, EventType.NODE_FINISHED, node_id=node_id)


def _descriptors_for_result(
    output: ArtifactStorePort,
    finalize_result: StageFinalizeResult,
    memory: bool,
) -> list[ArtifactDescriptor]:
    descriptors = [
        _descriptor(
            "output",
            output.results_dir,
            finalize_result.result_file,
            finalize_result.output_quote_spans if memory else None,
        )
    ]
    if finalize_result.findings_file is not None:
        descriptors.append(
            _descriptor(
                "findings",
                output.results_dir,
                finalize_result.findings_file,
                finalize_result.findings_quote_spans if memory else None,
            )
        )
    return descriptors


def _generated_file_descriptors(
    output: ArtifactStorePort,
    finalize_result: StageFinalizeResult,
) -> list[ArtifactDescriptor]:
    return [
        _descriptor("generated_file", output.results_dir, generated_file)
        for generated_file in finalize_result.generated_files
    ]


def _descriptor(
    kind: ArtifactKind, root: Path, path: Path, quote_spans: QuoteSpans | None = None
) -> ArtifactDescriptor:
    relative_path = path.relative_to(root).as_posix()
    size_bytes, sha256 = file_size_and_sha256(path)
    return ArtifactDescriptor(
        kind=kind,
        relative_path=relative_path,
        sha256=sha256,
        size_bytes=size_bytes,
        quote_spans=quote_spans,
    )

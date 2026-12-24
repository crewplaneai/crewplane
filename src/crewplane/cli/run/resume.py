from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from rich.console import Console

from crewplane.architecture.contracts import JsonObject
from crewplane.architecture.loader import is_builtin_implementation
from crewplane.artifacts.expansions import reconstruct_expansions
from crewplane.artifacts.memory.selections import (
    RECALL_RUN_PREFIX,
    RECALL_WORKFLOW_NAME,
    validate_historical_memory_selection,
)
from crewplane.artifacts.memory.work import SOURCE_BYTE_LIMIT
from crewplane.artifacts.resume.decision import ResumeDecision
from crewplane.artifacts.resume.validation import (
    ValidatedResumeFrontier,
    validate_resume_frontier,
)
from crewplane.artifacts.run_history import (
    RunHistoryError,
    RunHistoryRecord,
    find_same_context_runs,
)
from crewplane.core import platform
from crewplane.core.config import Config
from crewplane.core.preflight import (
    PreflightCompilationPreview,
    PreflightExecutionPlan,
)
from crewplane.core.preflight.source import PreflightWorkflowSource
from crewplane.core.review_checkpoint import checkpoint_node_is_eligible
from crewplane.core.review_checkpoint_state import CheckpointProjectObservation
from crewplane.runtime.execution.review_loop.candidate_identity import (
    project_fingerprint,
)
from crewplane.runtime.workspace.branch_export import (
    preview_branch_exports_from_history,
)

from .branch_export_output import print_branch_export_verifications
from .context import preview_execution_plan


@dataclass(frozen=True)
class SuccessfulRunLookup:
    """Bound duplicate lookup to successful runs without interrupted hydration."""

    manifest_bytes: int
    node_state_bytes: int


@dataclass(frozen=True)
class ResumePlan:
    workflow_identity: str
    decision: ResumeDecision
    frontier: ValidatedResumeFrontier | None = None

    @property
    def resumed_node_ids(self) -> tuple[str, ...]:
        if self.frontier is None:
            return ()
        return self.frontier.resumed_node_ids

    @property
    def checkpoint_node_ids(self) -> tuple[str, ...]:
        return () if self.frontier is None else self.frontier.checkpoint_node_ids


def require_filesystem_artifacts_backend(config: Config) -> None:
    if filesystem_artifacts_backend_enabled(config):
        return
    raise RuntimeError(
        "Real execution requires the built-in filesystem artifacts backend in "
        "this release; non-filesystem artifact backends are limited to validate "
        "and dry-run."
    )


def filesystem_artifacts_backend_enabled(config: Config) -> bool:
    return is_builtin_implementation(
        "artifacts", config.settings.integrations.artifacts.implementation, "filesystem"
    )


def workflow_identity_for_source(
    source: PreflightWorkflowSource,
    project_root: Path,
) -> str:
    if source.root_workflow_path is None:
        raise ValueError("Workflow source is missing root_workflow_path for resume.")
    resolved_path = source.root_workflow_path.resolve(strict=False)
    resolved_root = project_root.resolve(strict=False)
    try:
        return resolved_path.relative_to(resolved_root).as_posix()
    except ValueError:
        return resolved_path.as_posix()


def build_resume_plan(
    config: Config,
    source: PreflightWorkflowSource,
    preview: PreflightCompilationPreview,
    project_root: Path,
    state_dir: Path,
    force: bool,
    successful_lookup: SuccessfulRunLookup | None = None,
) -> ResumePlan:
    workflow_identity = workflow_identity_for_source(source, project_root)
    if preview.workflow_signature is None or preview.workflow_name is None:
        raise ValueError("Successful preflight preview is required for resume.")
    require_filesystem_artifacts_backend(config)
    if force:
        return ResumePlan(
            workflow_identity=workflow_identity,
            decision=ResumeDecision(kind="execute_full"),
        )
    # Parent discovery also visits selector manifests before filtering by context.
    manifest_limit = (
        None if preview.workflow_name == RECALL_WORKFLOW_NAME else SOURCE_BYTE_LIMIT
    )
    records = find_same_context_runs(
        state_dir=state_dir,
        workflow_identity=workflow_identity,
        workflow_name=preview.workflow_name,
        workflow_signature=preview.workflow_signature,
        manifest_limit=successful_lookup.manifest_bytes
        if successful_lookup
        else manifest_limit,
        limited_prefix="" if successful_lookup else RECALL_RUN_PREFIX,
    )
    if successful_lookup:
        records = tuple(
            record for record in records if record.manifest.status == "succeeded"
        )
    validation_plan = preview_execution_plan(preview, project_root, state_dir)
    return artifact_valid_history_plan(
        workflow_identity,
        records,
        validation_plan,
        state_dir,
        node_state_limit=successful_lookup.node_state_bytes
        if successful_lookup
        else None,
    )


def print_dry_run_resume_advisory(
    config: Config,
    source: PreflightWorkflowSource,
    preview: PreflightCompilationPreview,
    project_root: Path,
    state_dir: Path,
    force: bool,
    console: Console,
) -> None:
    if preview.pending_memory_roles:
        console.print("Resume advisory unavailable until recall completes.")
        return
    if not filesystem_artifacts_backend_enabled(config):
        console.print(
            "Resume advisory: unavailable for non-filesystem artifact backends."
        )
        return
    try:
        resume_plan = build_resume_plan(
            config,
            source,
            preview,
            project_root,
            state_dir,
            force,
        )
    except (ValueError, PermissionError, RunHistoryError) as exc:
        console.print(f"Resume advisory: unavailable ({exc})")
        return
    match resume_plan.decision.kind:
        case "skip":
            successful_run = resume_plan.decision.successful_run
            branch_export_records: tuple[JsonObject, ...] = ()
            if successful_run is not None:
                branch_plan = prepare_historical_plan(
                    preview, successful_run, project_root
                )
                branch_export_records = preview_branch_exports_from_history(
                    branch_plan,
                    successful_run,
                )
                if _branch_export_verification_failed(branch_export_records):
                    print_branch_export_verifications(branch_export_records, console)
                    console.print(
                        "Resume advisory: unavailable "
                        "(branch export verification failed)"
                    )
                    return
            console.print("Resume advisory: would_skip")
            if branch_export_records:
                print_branch_export_verifications(
                    branch_export_records,
                    console,
                )
        case "resume":
            source_run = resume_plan.decision.resume_source
            source_run_id = (
                source_run.manifest.run_id if source_run is not None else "unknown"
            )
            resumed_nodes = ", ".join(resume_plan.resumed_node_ids)
            console.print(
                "Resume advisory: would_resume "
                f"{len(resume_plan.resumed_node_ids)} node(s) from {source_run_id} "
                f"(nodes: {resumed_nodes})"
            )
            if resume_plan.checkpoint_node_ids:
                console.print(
                    f"Review checkpoints: {len(resume_plan.checkpoint_node_ids)} checkpoint(s) "
                    f"from {source_run_id} (nodes: {', '.join(resume_plan.checkpoint_node_ids)})"
                )
        case "execute_full":
            console.print("Resume advisory: would_execute_full_run")
    if _uses_ephemeral_sensitive_fingerprints(preview):
        console.print(
            "Resume advisory: non-binding because sensitive fingerprints are ephemeral."
        )


def _branch_export_verification_failed(
    records: tuple[Mapping[str, object], ...],
) -> bool:
    return any(record.get("status") == "failed_verification" for record in records)


def prepare_historical_plan(
    preview: PreflightCompilationPreview,
    source_run: RunHistoryRecord,
    project_root: Path,
) -> PreflightExecutionPlan:
    plan = PreflightExecutionPlan.from_preview(
        preview=preview,
        run_id=source_run.manifest.run_id,
        run_key_name=source_run.manifest.run_key_name,
        project_root=project_root.as_posix(),
        context_root=project_root.as_posix(),
        manifest_root=(source_run.run_dir / "manifests").as_posix(),
        created_at=datetime.now(),
    )
    return reconstruct_expansions(plan, source_run.run_dir).plan


def artifact_valid_history_plan(
    workflow_identity: str,
    records: tuple[RunHistoryRecord, ...],
    validation_plan: PreflightExecutionPlan,
    state_dir: Path,
    node_state_limit: int | None = None,
) -> ResumePlan:
    for record in records:
        if record.manifest.status != "succeeded":
            continue
        validate_historical_memory_selection(validation_plan, record.run_dir)
        frontier = validate_resume_frontier(
            record, validation_plan, node_state_limit=node_state_limit
        )
        effective = frontier.effective_plan or validation_plan
        if len(frontier.resumed_node_ids) == len(effective.nodes) and len(
            effective.expansions
        ) == len(effective.foreach_templates):
            return ResumePlan(
                workflow_identity=workflow_identity,
                decision=ResumeDecision(kind="skip", successful_run=record),
            )
    if not platform.support_policy().interrupted_resume:
        return ResumePlan(
            workflow_identity=workflow_identity,
            decision=ResumeDecision(kind="execute_full"),
        )
    observation = None
    if _has_interrupted_history(records) and _has_project_root_checkpoint(
        validation_plan
    ):
        fingerprint = project_fingerprint(
            Path(validation_plan.project_root), (state_dir,)
        )
        observation = CheckpointProjectObservation(
            fingerprint=fingerprint, reliable=fingerprint is not None
        )
    fences: frozenset[str] = frozenset()
    for record in records:
        if record.manifest.status not in {"failed", "cancelled"}:
            continue
        validate_historical_memory_selection(validation_plan, record.run_dir)
        frontier = validate_resume_frontier(
            record, validation_plan, observation, fences
        )
        fences |= frontier.closed_checkpoint_ids
        if frontier.resumed_node_ids or frontier.checkpoint_node_ids:
            return ResumePlan(
                workflow_identity=workflow_identity,
                decision=ResumeDecision(kind="resume", resume_source=record),
                frontier=frontier,
            )
    return ResumePlan(
        workflow_identity=workflow_identity,
        decision=ResumeDecision(kind="execute_full"),
    )


def _has_interrupted_history(records: tuple[RunHistoryRecord, ...]) -> bool:
    return any(record.manifest.status in {"failed", "cancelled"} for record in records)


def _has_project_root_checkpoint(plan: PreflightExecutionPlan) -> bool:
    return any(
        checkpoint_node_is_eligible(node)
        and (node.workspace_policy is None or not node.workspace_policy.enabled)
        for node in [
            *plan.nodes,
            *(node for template in plan.foreach_templates for node in template.nodes),
        ]
    )


def _uses_ephemeral_sensitive_fingerprints(
    preview: PreflightCompilationPreview,
) -> bool:
    metadata = preview.fingerprint_metadata
    return bool(metadata.get("sensitive_values_required")) and not bool(
        metadata.get("fingerprint_key_persisted")
    )

"""Capture and persist complete verified invocation evidence."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from crewplane.architecture.contracts import NodeArtifactRequest
from crewplane.architecture.safe_file_reads import (
    FileReadLimitExceeded,
    read_contained_bytes,
)
from crewplane.architecture.safe_files import contained_regular_file
from crewplane.artifacts.expansions import reconstruct_expansions
from crewplane.artifacts.naming import node_state_relative_path
from crewplane.artifacts.verification import read_verified_node_artifact
from crewplane.core.execution_state import NodeState, RunManifest
from crewplane.core.memory.lesson_comparison import revision_digest
from crewplane.core.memory.packets import NodeEvidenceContext, PacketContents

from .outcomes import (
    STRUCTURED_LIMIT_BYTES,
    has_new_execution,
    node_invocation_outcome,
    read_invocations,
    read_process_evidence,
    read_review,
)
from .receipts import read_packet, save_packet
from .work import SOURCE_BYTE_LIMIT, IncompleteEvidence, NodeWork, required_producers

if TYPE_CHECKING:
    from pathlib import Path

    from crewplane.architecture.contracts.artifacts import VerifiedNodeArtifact
    from crewplane.core.memory.models import EvidenceReceipt
    from crewplane.core.memory.packets import EvidencePacket
    from crewplane.core.memory.query import MemoryQuery
    from crewplane.core.memory.selection import MemorySelection
    from crewplane.core.preflight.compiled_records import PreflightExecutionNode
    from crewplane.core.preflight.models import PreflightExecutionPlan

    from .outcomes import InvocationEvidence, ProcessEvidence, ReviewEvidence

TASK_SCOPE_CHARS = 1536
type _CompletedOutcome = Literal["succeeded", "failed"]


class NoEligibleEvidence(ValueError):
    """No new enabled, verified retained source can support extraction."""


def capture_evidence(
    plan: PreflightExecutionPlan, stages_dir: Path, results_dir: Path
) -> EvidencePacket:
    """Reverify source bindings even when reusing an existing sealed packet."""
    manifest, outcome = _read_completed_manifest(plan, stages_dir)
    collected = _collect_node_evidence(plan, manifest, stages_dir, results_dir)
    if not any(item.kind == "agent_output" for item in collected.evidence):
        raise NoEligibleEvidence(
            "No new usable retained evidence from memory-enabled nodes. "
            + " ".join(collected.omissions)
        )
    packet = PacketContents(
        parent_run_id=plan.run_id,
        parent_run_key=plan.run_key_name,
        workflow_signature=plan.workflow_signature,
        parent_outcome=outcome,
        captured_at=collected.captured_at,
        qualifications=collected.qualifications,
        nodes=collected.nodes,
        evidence=collected.evidence,
        omissions=collected.omissions,
    ).seal()
    saved = _read_saved_packet(plan, stages_dir, packet)
    if saved is not None:
        if saved.packet_digest != packet.packet_digest:
            raise ValueError(
                "Saved memory evidence no longer matches retained sources."
            )
        return saved
    save_packet(stages_dir, packet)
    return packet


def _matches_run(
    plan: PreflightExecutionPlan, run_id: str, run_key: str, signature: str
) -> bool:
    return (
        run_id == plan.run_id
        and run_key == plan.run_key_name
        and signature == plan.workflow_signature
    )


def _read_saved_packet(
    plan: PreflightExecutionPlan, stages_dir: Path, expected: EvidencePacket
) -> EvidencePacket | None:
    try:
        saved = read_packet(stages_dir, expected)
    except FileNotFoundError:
        return None
    if not _matches_run(
        plan, saved.parent_run_id, saved.parent_run_key, saved.workflow_signature
    ):
        raise ValueError(
            "Saved memory packet does not belong to the frozen parent plan."
        )
    return saved


def _read_completed_manifest(
    plan: PreflightExecutionPlan, stages_dir: Path
) -> tuple[RunManifest, _CompletedOutcome]:
    manifest = RunManifest.model_validate_json(
        read_contained_bytes(stages_dir, "manifests/run.json", SOURCE_BYTE_LIMIT)
    )
    outcome = manifest.status
    matches = (
        _matches_run(
            plan, manifest.run_id, manifest.run_key_name, manifest.workflow_signature
        )
        and manifest.workflow_name == plan.workflow_name
        and manifest.plan_schema_version == plan.plan_schema_version
    )
    if not matches and contained_regular_file(
        stages_dir, "manifests/memory/evidence.json"
    ):
        raise ValueError(
            "Saved memory packet does not belong to a matching parent run."
        )
    if outcome not in ("succeeded", "failed") or not matches:
        raise NoEligibleEvidence(
            "Memory extraction requires a matching completed, non-cancelled parent run."
        )
    return manifest, outcome


@dataclass(frozen=True)
class _CollectedNodeEvidence:
    captured_at: str
    qualifications: tuple[str, ...]
    evidence: tuple[EvidenceReceipt, ...]
    omissions: tuple[str, ...]
    nodes: tuple[NodeEvidenceContext, ...]


def _bounded_scope(query: MemoryQuery) -> str:
    parts: list[str] = []
    substitutions: list[tuple[int, str]] = []
    gaps = {ex.before_contribution for ex in query.exclusions}
    for index, item in enumerate(query.contributions):
        if index in gaps:
            parts.append("[source omitted]")
        if item.kind == "identifier" or not item.text:
            continue
        if (
            parts
            and index not in gaps
            and not (
                item.joins_previous or parts[-1][-1].isspace() or item.text[0].isspace()
            )
        ):
            parts.append("\n")
        if item.kind != "literal":
            substitutions.append((len(parts), item.kind))
        parts.append(item.text)

    if len(query.contributions) in gaps:
        parts.append("[source omitted]")
    return _fit_scope(parts, substitutions)


def _fit_scope(parts: list[str], substitutions: list[tuple[int, str]]) -> str:
    size = sum(map(len, parts))
    if size <= TASK_SCOPE_CHARS:
        return "".join(parts) or "task scope unavailable"

    # Shorten the largest substitutions in place so short inline values
    # stay attached to the instructions they qualify.
    suffix = " [scope truncated]"
    limit = TASK_SCOPE_CHARS - len(suffix)
    for index, kind in sorted(substitutions, key=lambda pair: -len(parts[pair[0]])):
        text = parts[index]
        marker = f"[{kind} truncated]"
        if len(text) <= len(marker):
            continue
        keep = max(0, len(text) - (size - limit) - len(marker))
        parts[index] = text[:keep] + marker
        size -= len(text) - len(parts[index])
        if size <= limit:
            break
    return "".join(parts)[:limit] + suffix


def _task_scope(selections: list[MemorySelection], node_id: str) -> tuple[str, ...]:
    roles_by_scope: dict[str, list[str]] = {}
    exclusions = []
    for selection in selections:
        if selection.node_id != node_id:
            continue
        query = selection.query
        roles_by_scope.setdefault(_bounded_scope(query), []).append(selection.role)
        if query.exclusions:
            reasons = sorted({ex.reason for ex in query.exclusions})
            exclusions.append(
                f"{selection.role}: {len(query.exclusions)} source exclusions ({', '.join(reasons)})."
            )
    scope = [f"{' and '.join(roles)}: {task}" for task, roles in roles_by_scope.items()]
    return tuple(scope + exclusions) or ("Frozen task scope unavailable.",)


def _collect_node_evidence(
    plan: PreflightExecutionPlan,
    manifest: RunManifest,
    stages_dir: Path,
    results_dir: Path,
) -> _CollectedNodeEvidence:
    expanded = reconstruct_expansions(plan, stages_dir)
    sources = _RunSources(
        plan,
        manifest,
        stages_dir,
        results_dir,
        read_invocations(stages_dir, plan.run_id),
        read_process_evidence(stages_dir, plan.run_id),
    )
    captured_at = datetime.now(UTC).isoformat()
    qualifications = (
        f"Parent workflow outcome: {manifest.status}. Success does not prove a lesson correct or tests passed.",
        "Agent-reported claims require support. Captured checks record provider observations. Framework lifecycle and process outcomes are context only.",
    )
    omissions = []
    for template in plan.foreach_templates:
        group = template.group_id
        if group not in expanded.invalid_groups or not any(
            node.memory for node in template.nodes
        ):
            continue
        # A failed parent may never have reached this group. Once a child has
        # produced work, its frozen expansion is needed to verify ownership.
        if manifest.status == "succeeded" or any(
            event["event_type"] == "invocation_finished"
            and str(event["node_id"]).startswith(f"{group}.")
            for event in sources.invocations.events
        ):
            raise IncompleteEvidence(f"Incomplete expansion for memory group {group}.")
        omissions.append(
            f"Generated group {group}: frozen expansion is unavailable or invalid."
        )
    evidence: list[EvidenceReceipt] = []
    nodes = []
    for node in expanded.plan.nodes:
        if not node.memory:
            continue
        try:
            output = sources.verified_output(node)
            if output is None:
                omissions.append(
                    f"{node.id}: entirely reused retained work; no new invocation evidence."
                )
                continue
            state, request = output
            review = read_review(stages_dir, node)
            nodes.append(
                sources.node_context(state, review, expanded.plan.memory_selections)
            )
            findings = (
                sources.read_findings(state, request, omissions)
                if node.findings
                else None
            )
            work = NodeWork(
                stages_dir, node, state, review, sources.invocations, captured_at
            )
            evidence.extend(work.collect(omissions, findings))
        except IncompleteEvidence:
            raise
        except (OSError, ValueError) as exc:
            omissions.append(
                f"{node.id}: retained evidence unavailable, invalid, or oversized ({type(exc).__name__}: {exc})."
            )
    return _CollectedNodeEvidence(
        captured_at, qualifications, tuple(evidence), tuple(omissions), tuple(nodes)
    )


@dataclass(frozen=True)
class _RunSources:
    plan: PreflightExecutionPlan
    manifest: RunManifest
    stages_dir: Path
    results_dir: Path
    invocations: InvocationEvidence
    processes: ProcessEvidence

    def verified_output(
        self, node: PreflightExecutionNode
    ) -> tuple[NodeState, NodeArtifactRequest] | None:
        if node.id in self.manifest.resumed_nodes:
            return None
        try:
            state = read_matching_node_state(
                self.plan, node, self.stages_dir, self.manifest.workflow_identity
            )
        except (OSError, ValueError) as exc:
            checkpoint = any(
                item.node_id == node.id
                for item in self.manifest.resumed_review_checkpoints
            )
            # Success requires every fresh node to publish state, even when
            # invocation logging is unavailable. A failed run may never reach it.
            if self.manifest.status != "succeeded" or checkpoint:
                selected = (
                    ()
                    if checkpoint
                    else read_review(self.stages_dir, node).selected or ()
                )
                if not required_producers(
                    self.stages_dir, node, self.invocations, selected
                ):
                    raise
            if isinstance(exc, FileReadLimitExceeded):
                raise IncompleteEvidence(
                    f"Incomplete evidence for {node.id}: node state exceeds "
                    f"the verification limit of {STRUCTURED_LIMIT_BYTES} bytes."
                ) from exc
            raise IncompleteEvidence(
                f"Incomplete invocation history for {node.id}."
            ) from exc
        if not has_new_execution(node, state, self.manifest, self.invocations):
            return None
        request = NodeArtifactRequest(node.id, node.artifact_contract)
        if any(
            item.kind == "output" and item.size_bytes > SOURCE_BYTE_LIMIT
            for item in state.artifacts
        ):
            raise IncompleteEvidence(
                f"Incomplete evidence for {node.id}: consolidated output exceeds "
                f"the verification limit of {SOURCE_BYTE_LIMIT} bytes."
            )
        try:
            read_verified_node_artifact(
                state, self.results_dir, request, "output", SOURCE_BYTE_LIMIT
            )
        except (OSError, ValueError) as exc:
            raise IncompleteEvidence(
                f"Unverified consolidated output for {node.id}."
            ) from exc
        return state, request

    def node_context(
        self,
        state: NodeState,
        review: ReviewEvidence,
        selections: list[MemorySelection],
    ) -> NodeEvidenceContext:
        node_id = state.node_id
        failed, invocation_context = node_invocation_outcome(node_id, self.invocations)
        return NodeEvidenceContext(
            node_id=node_id,
            failed_invocations=failed,
            task_scope=_task_scope(selections, node_id),
            recalled_revisions=tuple(
                dict.fromkeys(
                    (section.path, revision_digest(section))
                    for selection in selections
                    if selection.node_id == node_id
                    for section in selection.selected
                )
            ),
            qualifications=(
                *invocation_context,
                *review.qualifications,
                *self.processes.qualifications(node_id),
            ),
            provenance=_node_provenance(
                state, self.manifest, self.invocations, self.stages_dir
            ),
        )

    def read_findings(
        self, state: NodeState, request: NodeArtifactRequest, omissions: list[str]
    ) -> VerifiedNodeArtifact | None:
        try:
            return read_verified_node_artifact(
                state, self.results_dir, request, "findings", SOURCE_BYTE_LIMIT
            )
        except (OSError, ValueError) as exc:
            omissions.append(
                f"{request.node_id}: findings unavailable ({type(exc).__name__}: {exc})."
            )
            return None


def read_matching_node_state(
    plan: PreflightExecutionPlan,
    node: PreflightExecutionNode,
    stages_dir: Path,
    workflow_identity: str,
) -> NodeState:
    """Bind the descriptors used for memory verification to one run and node."""
    payload = read_contained_bytes(
        stages_dir, node_state_relative_path(node.id).as_posix(), STRUCTURED_LIMIT_BYTES
    )
    state = NodeState.model_validate_json(payload)
    if (
        not _matches_run(
            plan, state.run_id, state.run_key_name, state.workflow_signature
        )
        or state.workflow_identity != workflow_identity
        or state.workflow_name != plan.workflow_name
        or state.plan_schema_version != plan.plan_schema_version
        or state.node_id != node.id
        or state.expansion != node.expansion
    ):
        raise ValueError("node state identity mismatch")
    return state


def _node_provenance(
    state: NodeState,
    manifest: RunManifest,
    invocations: InvocationEvidence,
    stages_dir: Path,
) -> tuple[str, ...]:
    lineage = [f"Parent workflow signature: {state.workflow_signature}"]
    if invocations.source_sha256 is not None:
        lineage.append(
            f"Framework event source: {stages_dir / 'logs/events.ndjson'}; SHA256 {invocations.source_sha256}"
        )
    if state.resume_origin is not None:
        lineage.append(
            "Includes resumed work: " + state.resume_origin.model_dump_json()
        )
    for checkpoint in manifest.resumed_review_checkpoints:
        if checkpoint.node_id == state.node_id:
            lineage.append(
                "Checkpoint reuse plus new invocations: " + checkpoint.model_dump_json()
            )
    if state.workspace is not None:
        lineage.append(
            "Retained workspace provenance: "
            + json.dumps(state.workspace, sort_keys=True)
        )
    return tuple(lineage)

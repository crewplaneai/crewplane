"""Capture verified retained evidence, pack bounded packets, and persist them."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from crewplane.architecture.contracts import NodeArtifactRequest
from crewplane.architecture.safe_file_reads import read_contained_bytes
from crewplane.artifacts.atomic import json_bytes
from crewplane.artifacts.expansions import reconstruct_expansions
from crewplane.artifacts.naming import node_state_relative_path
from crewplane.artifacts.verification import read_verified_node_artifact
from crewplane.core.execution_state import NodeState, RunManifest
from crewplane.core.memory.packets import NodeEvidenceContext, PacketContents

from .evidence_priority import selection_order
from .outcomes import (
    STRUCTURED_LIMIT_BYTES,
    has_new_execution,
    node_invocation_outcome,
    read_invocations,
    read_process_evidence,
    read_review,
)
from .receipts import PACKET_LIMIT_BYTES, read_packet, save_packet
from .work import SOURCE_BYTE_LIMIT, NodeWork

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
    """Reuse a saved packet or capture and persist evidence for the frozen plan.

    A valid saved packet matching the plan's run ID, run key, and workflow
    signature is returned without rechecking retained sources. If no packet
    exists, capture requires a matching succeeded or failed run manifest and
    collects verified artifacts from memory-enabled nodes with new execution.
    Receipts follow expanded-plan and numeric invocation order. Primary output
    excerpts retain the first 4096 characters at most. Verified findings beyond
    that prefix can appear in a separate supplement from the same invocation.

    Per-node I/O, validation, and decoding failures become omissions. Receipts
    already collected from that node remain eligible. Invocation failures and
    unavailable lifecycle, review, or process evidence remain explicit in the
    qualifications rather than being treated as proof of success. Run-level
    validation and I/O failures propagate.

    A new packet retains mandatory outcome context, fits within 64 KiB, and
    contains at least one complete receipt. It is atomically saved to
    ``stages_dir/manifests/memory/evidence.json`` before being returned.

    Args:
        plan: Frozen parent execution plan identifying the run and enabled nodes.
        stages_dir: Parent run's retained execution-stage directory.
        results_dir: Parent run's retained execution-results directory.

    Returns:
        The matching saved packet or the newly persisted evidence packet.

    Raises:
        NoEligibleEvidence: The parent is ineligible, no usable new evidence
            remains, no complete receipt fits, or mandatory context exceeds
            the packet bound.
        ValueError: Saved-packet identity or other run-level validation fails.
        OSError: A run-level read or packet persistence operation fails.
    """
    saved = _read_saved_packet(plan, stages_dir)
    if saved is not None:
        return saved
    manifest, outcome = _read_completed_manifest(plan, stages_dir)
    collected = _collect_node_evidence(plan, manifest, stages_dir, results_dir)
    if not collected.evidence:
        raise NoEligibleEvidence(
            "No new usable retained evidence from memory-enabled nodes. "
            + " ".join(collected.omissions)
        )
    packet = pack_evidence(
        plan,
        outcome,
        collected.captured_at,
        collected.qualifications,
        collected.evidence,
        collected.omissions,
        collected.nodes,
    )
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
    plan: PreflightExecutionPlan, stages_dir: Path
) -> EvidencePacket | None:
    try:
        saved = read_packet(stages_dir)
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
    if outcome not in ("succeeded", "failed") or not _matches_run(
        plan, manifest.run_id, manifest.run_key_name, manifest.workflow_signature
    ):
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
    omissions = [
        f"Generated group {group}: frozen expansion is unavailable or invalid."
        for group in sorted(expanded.invalid_groups)
    ]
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
                sources.read_findings(request, omissions) if node.findings else None
            )
            work = NodeWork(
                stages_dir, node, state, review, sources.invocations, captured_at
            )
            evidence.extend(work.collect(omissions, findings))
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
        state = _read_matching_node_state(self.plan, node, self.stages_dir)
        if not has_new_execution(node, state, self.manifest, self.invocations):
            return None
        request = NodeArtifactRequest(node.id, node.artifact_contract)
        self._read_artifact(request, "output")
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
        self, request: NodeArtifactRequest, omissions: list[str]
    ) -> VerifiedNodeArtifact | None:
        try:
            return self._read_artifact(request, "findings")
        except (OSError, ValueError) as exc:
            omissions.append(
                f"{request.node_id}: findings unavailable ({type(exc).__name__}: {exc})."
            )
            return None

    def _read_artifact(
        self, request: NodeArtifactRequest, kind: Literal["output", "findings"]
    ) -> VerifiedNodeArtifact:
        return read_verified_node_artifact(
            self.stages_dir,
            self.results_dir,
            request,
            kind,
            SOURCE_BYTE_LIMIT,
            STRUCTURED_LIMIT_BYTES,
        )


def _read_matching_node_state(
    plan: PreflightExecutionPlan, node: PreflightExecutionNode, stages_dir: Path
) -> NodeState:
    state = NodeState.model_validate_json(
        read_contained_bytes(
            stages_dir,
            node_state_relative_path(node.id).as_posix(),
            STRUCTURED_LIMIT_BYTES,
        )
    )
    if (
        not _matches_run(
            plan, state.run_id, state.run_key_name, state.workflow_signature
        )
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


def pack_evidence(
    plan: PreflightExecutionPlan,
    outcome: _CompletedOutcome,
    captured_at: str,
    qualifications: tuple[str, ...],
    evidence: tuple[EvidenceReceipt, ...],
    omissions: tuple[str, ...],
    nodes: tuple[NodeEvidenceContext, ...] = (),
) -> EvidencePacket:
    """Return an in-memory packet with whole receipts in their original input order.

    Reserve space for mandatory context before selecting receipts by priority.
    ``capture_evidence`` saves the returned packet.
    """
    context = PacketContents(
        parent_run_id=plan.run_id,
        parent_run_key=plan.run_key_name,
        workflow_signature=plan.workflow_signature,
        parent_outcome=outcome,
        qualifications=qualifications,
        nodes=nodes,
        evidence=(),
        omissions=omissions,
        captured_at=captured_at,
    )
    if not _fits_packet_limit(context.seal()):
        raise NoEligibleEvidence(
            "Mandatory outcome qualifiers exceed the 64 KiB memory packet bound; extraction skipped rather than omitting uncertainty."
        )
    return _select_receipts(context, evidence)


def _fits_packet_limit(packet: EvidencePacket) -> bool:
    return len(json_bytes(packet.model_dump(mode="json"))) <= PACKET_LIMIT_BYTES


def _candidate_packet(
    context: PacketContents,
    evidence: tuple[EvidenceReceipt, ...],
    omissions: tuple[str, ...],
) -> EvidencePacket:
    return PacketContents.model_validate(
        {**dict(context), "evidence": evidence, "omissions": omissions}
    ).seal()


def _select_receipts(
    context: PacketContents, evidence: tuple[EvidenceReceipt, ...]
) -> EvidencePacket:
    labels = [
        f"{item.node_id}: {'selected ' if item.selected else ''}{item.role or ''} {item.kind}"
        for item in evidence
    ]
    excluded = Counter(labels)
    selected: set[int] = set()
    packet = None
    for index in selection_order(evidence):
        label = labels[index]
        excluded[label] -= 1
        items = tuple(evidence[i] for i in sorted((*selected, index)))
        omissions = context.omissions + tuple(
            f"{name}: {count} omitted by packet byte bound."
            for name, count in sorted(excluded.items())
            if count
        )
        candidate = _candidate_packet(context, items, omissions)
        if _fits_packet_limit(candidate):
            selected.add(index)
            packet = candidate
        else:
            excluded[label] += 1
    if packet and any(
        item.kind in {"agent_output", "captured_check"} for item in packet.evidence
    ):
        return packet
    raise NoEligibleEvidence(
        "No complete work evidence fits with mandatory context and omissions."
    )

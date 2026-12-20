"""Verify independent work sources and attach only matching terminal observations."""

import hashlib
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from crewplane.architecture.contracts import JsonObject
from crewplane.architecture.contracts.artifacts import (
    RESULT_EXCERPT_CHARS,
    QuoteSpans,
    VerifiedNodeArtifact,
)
from crewplane.architecture.contracts.checks import CheckCapture
from crewplane.architecture.safe_file_reads import read_contained_bytes
from crewplane.artifacts.failure_artifacts import is_synthetic_invocation_failure
from crewplane.artifacts.results.findings import (
    FINDINGS_BLOCK_PATTERN,
    FindingsExtractionError,
    extract_findings_content,
)
from crewplane.core.execution_state import MemoryOutput, NodeState
from crewplane.core.memory.markdown import (
    SectionBudgetExceeded,
    excerpt_reference_definitions,
)
from crewplane.core.memory.models import EvidenceReceipt, digest_payload
from crewplane.core.preflight.compiled_records import PreflightExecutionNode
from crewplane.core.review_contract import REQUIRED_EMPTY_SENTINEL, REVIEW_SECTIONS

from .outcomes import InvocationEvidence, ReviewEvidence
from .outputs import output_provider
from .receipts import PACKET_LIMIT_BYTES

SOURCE_BYTE_LIMIT = 16 * 1024 * 1024


@dataclass(frozen=True)
class NodeWork:
    stages_dir: Path
    node: PreflightExecutionNode
    state: NodeState
    review: ReviewEvidence
    invocations: InvocationEvidence
    captured_at: str

    def collect(
        self, omissions: list[str], findings: VerifiedNodeArtifact | None = None
    ) -> list[EvidenceReceipt]:
        state = self.state
        if state.memory_outputs is None or state.omitted_memory_outputs:
            count = state.omitted_memory_outputs or "all"
            omissions.append(
                f"{state.node_id}: {count} invocation descriptors omitted or rejected from node history."
            )
        history = state.memory_outputs or []
        counts = Counter(item.relative_path for item in history)
        order = {p.task_id: i for i, p in enumerate(self.node.provider_records)}
        reviewers = {
            p.task_id for p in self.node.provider_records if p.role == "reviewer"
        }
        receipts: list[EvidenceReceipt] = []
        missing: dict[str, list[str]] = {}
        for item in sorted(
            history,
            key=lambda d: (
                d.audit_round_num or 0,
                d.round_num,
                d.role == "reviewer",
                order.get(d.task_id, -1),
            ),
        ):
            label = (
                f"{item.task_id} audit {item.audit_round_num} round {item.round_num}"
            )
            observations: list[EvidenceReceipt] = []
            try:
                if counts[item.relative_path] != 1:
                    raise ValueError("duplicate source")
                provider = output_provider(self.node, item)
                event = self._terminal(item, provider.provider)
                if state.resume_origin and event is None:
                    raise ValueError("no current invocation for resumed output")
                selected = self._selection(item, bool(reviewers))
                disputed = selected is not None and selected != item.selected
                if event:
                    capture = _accepted_checks(event)
                    if capture:
                        if capture.incomplete or any(
                            c.incomplete for c in capture.observations
                        ):
                            missing.setdefault("check capture incomplete", []).append(
                                label
                            )
                        observations = self._check_receipts(
                            item, event, None if disputed else selected, capture
                        )
                if disputed:
                    missing.setdefault(
                        f"{item.role} output unavailable due to selection mismatch", []
                    ).append(label)
                    receipts.extend(observations)
                    continue
                receipt, text = self._agent_receipt(item, event, selected)
            except (ValueError, OSError) as exc:
                reason = f"{'selected ' if item.selected else ''}{item.role} output unavailable or invalid ({type(exc).__name__})"
                missing.setdefault(reason, []).append(label)
            else:
                receipts.append(receipt)
                try:
                    supplement = _findings_receipt(receipt, text, findings)
                except (ValueError, FindingsExtractionError):
                    missing.setdefault("findings attribution unavailable", []).append(
                        label
                    )
                else:
                    if supplement:
                        receipts.append(supplement)
            receipts.extend(observations)
        verified_reviewers = {
            r.task_id
            for r in receipts
            if r.kind == "agent_output" and r.role == "reviewer" and r.selected
        }
        if absent := reviewers - verified_reviewers:
            missing[
                "verified final review unavailable. Earlier claims cannot establish resolution alone"
            ] = sorted(absent)
        for reason, labels in missing.items():
            examples = ", ".join(labels[:3])
            more = f" and {len(labels) - 3} more" if len(labels) > 3 else ""
            omissions.append(f"{state.node_id}: {examples}{more}: {reason}.")
        return receipts

    def _terminal(self, item: MemoryOutput, provider: str) -> JsonObject | None:
        events = [
            e
            for e in self.invocations.events
            if e["node_id"] == self.node.id
            and e["task_id"] == item.task_id
            and e.get("audit_round_num") == item.audit_round_num
            and e["round_num"] == item.round_num
            and e["event_type"] != "invocation_started"
        ]
        if not events:
            return None
        event = events[0]
        if (
            len(events) != 1
            or event["provider"] != provider
            or event["role"] != item.role
            or event["event_type"] != "invocation_finished"
            or event.get("output_extraction_status") not in (None, "success")
            or (
                event.get("output_file") is not None
                and event["output_file"] != str(self.stages_dir / item.relative_path)
            )
        ):
            raise ValueError("Ambiguous or failed invocation.")
        return event

    def _selection(self, item: MemoryOutput, review_requested: bool) -> bool | None:
        if self.review.selected is None:
            return None
        if review_requested:
            return any(
                entry.producer_file == self.stages_dir / item.relative_path
                and (
                    entry.task_id,
                    entry.role,
                    entry.producer_audit or entry.audit_round_num,
                    entry.producer_round or entry.round_num,
                    entry.sha256,
                    entry.size_bytes,
                )
                == (
                    item.task_id,
                    item.role,
                    item.audit_round_num,
                    item.round_num,
                    item.sha256,
                    item.size_bytes,
                )
                for entry in self.review.selected
            )
        return item.selected

    def _agent_receipt(
        self, item: MemoryOutput, event: JsonObject | None, selected: bool | None
    ) -> tuple[EvidenceReceipt, str]:
        if item.size_bytes > SOURCE_BYTE_LIMIT:
            raise ValueError("Oversized invocation.")
        data = read_contained_bytes(
            self.stages_dir, item.relative_path, item.size_bytes
        )
        if (
            len(data) != item.size_bytes
            or hashlib.sha256(data).hexdigest() != item.sha256
        ):
            raise ValueError("Invocation bytes changed.")
        text = data.decode("utf-8")
        if not text.strip() or is_synthetic_invocation_failure(text):
            raise ValueError("No agent output.")
        excerpt = text[:RESULT_EXCERPT_CHARS]
        limits = []
        if len(text) > len(excerpt):
            limits.append(
                f"Excerpt includes only the first {RESULT_EXCERPT_CHARS} characters; original source SHA256 covers the complete retained artifact."
            )
        attempt = event.get("attempt_count") if event else None
        if type(attempt) is not int or attempt < 1:
            attempt = None
        receipt = EvidenceReceipt(
            evidence_id="e-"
            + digest_payload(
                (
                    self.state.run_id,
                    self.state.run_key_name,
                    self.node.id,
                    item.task_id,
                    item.audit_round_num,
                    item.round_num,
                    attempt,
                    "agent_output",
                    item.relative_path,
                    item.sha256,
                )
            )[:24],
            kind="agent_output",
            task_id=item.task_id,
            role=item.role,
            round_num=item.round_num,
            audit_round_num=item.audit_round_num,
            attempt=attempt,
            selected=selected,
            source_locator=(self.stages_dir / item.relative_path).as_posix(),
            source_sha256=item.sha256,
            excerpt=excerpt,
            quote_spans=_review_spans(text) if item.role == "reviewer" else None,
            excerpt_sha256=hashlib.sha256(excerpt.encode()).hexdigest(),
            observed_at=str(event["timestamp"]) if event else self.state.completed_at,
            captured_at=self.captured_at,
            run_id=self.state.run_id,
            node_id=self.node.id,
            qualifications=tuple(limits),
        )
        return _with_references(receipt, text), text

    def _check_receipts(
        self,
        item: MemoryOutput,
        event: JsonObject,
        selected: bool | None,
        checks: CheckCapture,
    ) -> list[EvidenceReceipt]:
        digest = self.invocations.source_sha256
        if not digest:
            return []
        result = []
        for check in checks.observations:
            excerpt = check.model_dump_json()
            result.append(
                EvidenceReceipt(
                    evidence_id="e-"
                    + digest_payload(
                        (
                            self.state.run_id,
                            self.state.run_key_name,
                            self.node.id,
                            item.task_id,
                            item.role,
                            item.audit_round_num,
                            item.round_num,
                            "captured_check",
                            digest,
                            check.ordinal,
                            excerpt,
                        )
                    )[:24],
                    kind="captured_check",
                    task_id=item.task_id,
                    role=item.role,
                    round_num=item.round_num,
                    audit_round_num=item.audit_round_num,
                    attempt=check.attempt,
                    selected=selected,
                    source_locator=(self.stages_dir / "logs/events.ndjson").as_posix(),
                    source_sha256=digest,
                    excerpt=excerpt,
                    quote_spans=(),
                    excerpt_sha256=hashlib.sha256(excerpt.encode()).hexdigest(),
                    observed_at=str(event["timestamp"]),
                    captured_at=self.captured_at,
                    run_id=self.state.run_id,
                    node_id=self.node.id,
                )
            )
        return result


def _accepted_checks(event: JsonObject) -> CheckCapture | None:
    try:
        return CheckCapture.from_event(event.get("checks"), event.get("attempt_count"))
    except ValueError:
        return CheckCapture(incomplete=True)


def _with_references(receipt: EvidenceReceipt, text: str) -> EvidenceReceipt:
    try:
        definitions = excerpt_reference_definitions(
            text, receipt.excerpt, PACKET_LIMIT_BYTES
        )
    except SectionBudgetExceeded:
        warning = "Reference definitions exceed processing limits. Consult the retained source for reference links."
        return receipt.model_copy(
            update={"qualifications": (*receipt.qualifications, warning)}
        )
    return receipt.model_copy(update={"quote_reference_definitions": definitions})


def _findings_receipt(
    origin: EvidenceReceipt, text: str, findings: VerifiedNodeArtifact | None
) -> EvidenceReceipt | None:
    if (
        findings is None
        or not origin.selected
        or origin.role != "executor"
        or len(text) == len(origin.excerpt)
    ):
        return None
    content = extract_findings_content(text, Path(origin.source_locator))
    if FINDINGS_BLOCK_PATTERN.search(origin.excerpt):
        return None
    if content.encode() not in findings.payload:
        raise ValueError("Findings do not match the selected executor.")
    excerpt = content[:RESULT_EXCERPT_CHARS]
    limits = [
        f"Findings from {origin.evidence_id}. This is the same invocation and provides no independent corroboration."
    ]
    if len(content) > len(excerpt):
        limits.append(f"Findings truncated after {RESULT_EXCERPT_CHARS} characters.")
    receipt = origin.model_copy(
        update={
            "evidence_id": "e-"
            + digest_payload((origin.evidence_id, "findings", findings.sha256))[:24],
            # Keep links and replacement authority bound to the original report.
            "provenance": (
                f"Verified against {findings.path.as_posix()} SHA256 {findings.sha256}.",
            ),
            "excerpt": excerpt,
            "excerpt_sha256": hashlib.sha256(excerpt.encode()).hexdigest(),
            "quote_reference_definitions": "",
            "qualifications": tuple(limits),
        }
    )
    return _with_references(receipt, text)


def _review_spans(text: str) -> QuoteSpans:
    """Only section bodies of normalized reviews may authorize changes."""
    spans = []
    start = 0
    markers = [f"## {name}\n" for _, name in REVIEW_SECTIONS] + ["---\nVERDICT: "]
    for marker, following in zip(markers, markers[1:], strict=False):
        if start >= RESULT_EXCERPT_CHARS:
            break
        if not text.startswith(marker, start):
            return ()
        start += len(marker)
        boundary = text.find("\n\n" + following, start)
        if boundary == -1:
            return ()
        end = min(boundary, RESULT_EXCERPT_CHARS)
        if start < end and text[start:end].strip() not in ("", REQUIRED_EMPTY_SENTINEL):
            spans.append((start, end))
        start = boundary + 2
    return tuple(spans)

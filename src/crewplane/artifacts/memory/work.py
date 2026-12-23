"""Verify independent work sources and attach only matching terminal observations."""

import hashlib
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypedDict

from crewplane.architecture.contracts import JsonObject
from crewplane.architecture.contracts.artifacts import (
    RESULT_EXCERPT_CHARS,
    QuoteSpans,
    VerifiedNodeArtifact,
)
from crewplane.architecture.contracts.checks import CheckCapture, CheckObservation
from crewplane.architecture.safe_file_reads import read_contained_bytes
from crewplane.artifacts.failure_artifacts import is_synthetic_invocation_failure
from crewplane.artifacts.results.findings import (
    FINDINGS_BLOCK_PATTERN,
    FindingsExtractionError,
    extract_findings_content,
)
from crewplane.artifacts.results.review_loop_status import ReviewLoopStatusEntry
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
_OMISSION_EXAMPLE_LIMIT = 3


class _InvocationFields(TypedDict):
    task_id: str
    role: Literal["executor", "reviewer"]
    round_num: int
    audit_round_num: int | None
    selected: bool | None
    observed_at: str
    captured_at: str
    run_id: str
    node_id: str


@dataclass(frozen=True)
class NodeWork:
    """Verify one node's retained reports against its history, review and invocation log."""

    stages_dir: Path
    node: PreflightExecutionNode
    state: NodeState
    review: ReviewEvidence
    invocations: InvocationEvidence
    captured_at: str

    def collect(
        self, omissions: list[str], findings: VerifiedNodeArtifact | None = None
    ) -> list[EvidenceReceipt]:
        """Return receipts in audit, round, role and provider order.

        Append history gaps and grouped evidence failures to omissions. Each
        report precedes its optional findings and checks. Independent checks
        survive a disputed or invalid report, and failed findings attribution
        leaves the verified report intact.
        """
        history = self._ordered_history(omissions)
        counts = Counter(item.relative_path for item in history)
        reviewers = {
            p.task_id for p in self.node.provider_records if p.role == "reviewer"
        }
        receipts: list[EvidenceReceipt] = []
        missing: dict[str, list[str]] = {}
        for item in history:
            receipts.extend(
                self._collect_invocation(
                    item, counts, bool(reviewers), findings, missing
                )
            )
        _record_missing_reviews(reviewers, receipts, missing)
        for reason, labels in missing.items():
            examples = ", ".join(labels[:_OMISSION_EXAMPLE_LIMIT])
            remaining = len(labels) - _OMISSION_EXAMPLE_LIMIT
            more = f" and {remaining} more" if remaining > 0 else ""
            omissions.append(f"{self.state.node_id}: {examples}{more}: {reason}.")
        return receipts

    def _ordered_history(self, omissions: list[str]) -> list[MemoryOutput]:
        state = self.state
        if state.memory_outputs is None or state.omitted_memory_outputs:
            count = state.omitted_memory_outputs or "all"
            omissions.append(
                f"{state.node_id}: {count} invocation descriptors omitted or rejected from node history."
            )
        order = {p.task_id: i for i, p in enumerate(self.node.provider_records)}
        return sorted(
            state.memory_outputs or [],
            key=lambda item: (
                item.audit_round_num or 0,
                item.round_num,
                item.role == "reviewer",
                order.get(item.task_id, -1),
            ),
        )

    def _collect_invocation(
        self,
        item: MemoryOutput,
        counts: Counter[str],
        review_requested: bool,
        findings: VerifiedNodeArtifact | None,
        missing: dict[str, list[str]],
    ) -> list[EvidenceReceipt]:
        label = _invocation_label(item)
        observations: list[EvidenceReceipt] = []
        try:
            event = self._terminal(item, counts)
            selected = self._selection(item, review_requested)
            disputed = selected is not None and selected != item.selected
            observations = self._check_receipts(
                item, event, None if disputed else selected, missing
            )
            if disputed:
                reason = f"{item.role} output unavailable due to selection mismatch"
                missing.setdefault(reason, []).append(label)
                return observations
            text = self._verified_output(item)
            receipt = self._agent_receipt(item, event, selected, text)
        except (ValueError, OSError) as exc:
            prefix = "selected " if item.selected else ""
            reason = f"{prefix}{item.role} output unavailable or invalid ({type(exc).__name__})"
            missing.setdefault(reason, []).append(label)
            return observations

        try:
            supplement = _findings_receipt(receipt, text, findings)
        except (ValueError, FindingsExtractionError):
            missing.setdefault("findings attribution unavailable", []).append(label)
            supplement = None
        if supplement:
            return [receipt, supplement, *observations]
        return [receipt, *observations]

    def _terminal(self, item: MemoryOutput, counts: Counter[str]) -> JsonObject | None:
        if counts[item.relative_path] != 1:
            raise ValueError("duplicate source")
        provider = output_provider(self.node, item).provider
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
            if self.state.resume_origin:
                raise ValueError("no current invocation for resumed output")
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
        if not review_requested:
            return item.selected
        return any(
            self._matches_producer(item, entry) for entry in self.review.selected
        )

    def _matches_producer(
        self, item: MemoryOutput, entry: ReviewLoopStatusEntry
    ) -> bool:
        return (
            entry.producer_file == self.stages_dir / item.relative_path
            and entry.task_id == item.task_id
            and entry.role == item.role
            and (entry.producer_audit or entry.audit_round_num) == item.audit_round_num
            and (entry.producer_round or entry.round_num) == item.round_num
            and entry.sha256 == item.sha256
            and entry.size_bytes == item.size_bytes
        )

    def _verified_output(self, item: MemoryOutput) -> str:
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
        return text

    def _agent_receipt(
        self,
        item: MemoryOutput,
        event: JsonObject | None,
        selected: bool | None,
        text: str,
    ) -> EvidenceReceipt:
        excerpt = text[:RESULT_EXCERPT_CHARS]
        limits = []
        if len(text) > len(excerpt):
            limits.append(
                f"Excerpt includes only the first {RESULT_EXCERPT_CHARS} characters; original source SHA256 covers the complete retained artifact."
            )
        attempt = _attempt_count(event)
        receipt = EvidenceReceipt(
            evidence_id=self._invocation_id(
                item,
                item.audit_round_num,
                item.round_num,
                attempt,
                "agent_output",
                item.relative_path,
                item.sha256,
            ),
            kind="agent_output",
            attempt=attempt,
            source_locator=(self.stages_dir / item.relative_path).as_posix(),
            source_sha256=item.sha256,
            excerpt=excerpt,
            quote_spans=_review_spans(text) if item.role == "reviewer" else None,
            excerpt_sha256=_excerpt_sha256(excerpt),
            qualifications=tuple(limits),
            **self._invocation_fields(item, event, selected),
        )
        return _with_references(receipt, text)

    def _check_receipts(
        self,
        item: MemoryOutput,
        event: JsonObject | None,
        selected: bool | None,
        missing: dict[str, list[str]],
    ) -> list[EvidenceReceipt]:
        if not event:
            return []
        checks = _accepted_checks(event)
        if not checks:
            return []
        if checks.incomplete or any(c.incomplete for c in checks.observations):
            missing.setdefault("check capture incomplete", []).append(
                _invocation_label(item)
            )
        digest = self.invocations.source_sha256
        if not digest:
            return []
        return [
            self._check_receipt(item, event, selected, digest, check)
            for check in checks.observations
        ]

    def _check_receipt(
        self,
        item: MemoryOutput,
        event: JsonObject,
        selected: bool | None,
        digest: str,
        check: CheckObservation,
    ) -> EvidenceReceipt:
        excerpt = check.model_dump_json()
        return EvidenceReceipt(
            evidence_id=self._invocation_id(
                item,
                item.role,
                item.audit_round_num,
                item.round_num,
                "captured_check",
                digest,
                check.ordinal,
                excerpt,
            ),
            kind="captured_check",
            attempt=check.attempt,
            source_locator=(self.stages_dir / "logs/events.ndjson").as_posix(),
            source_sha256=digest,
            excerpt=excerpt,
            quote_spans=(),
            excerpt_sha256=_excerpt_sha256(excerpt),
            **self._invocation_fields(item, event, selected),
        )

    def _invocation_id(self, item: MemoryOutput, *details: object) -> str:
        return _evidence_id(
            self.state.run_id,
            self.state.run_key_name,
            self.node.id,
            item.task_id,
            *details,
        )

    def _invocation_fields(
        self, item: MemoryOutput, event: JsonObject | None, selected: bool | None
    ) -> _InvocationFields:
        return _InvocationFields(
            task_id=item.task_id,
            role=item.role,
            round_num=item.round_num,
            audit_round_num=item.audit_round_num,
            selected=selected,
            observed_at=str(event["timestamp"]) if event else self.state.completed_at,
            captured_at=self.captured_at,
            run_id=self.state.run_id,
            node_id=self.node.id,
        )


def _record_missing_reviews(
    reviewers: set[str], receipts: list[EvidenceReceipt], missing: dict[str, list[str]]
) -> None:
    verified = {
        r.task_id
        for r in receipts
        if r.kind == "agent_output" and r.role == "reviewer" and r.selected
    }
    if absent := reviewers - verified:
        missing[
            "verified final review unavailable. Earlier claims cannot establish resolution alone"
        ] = sorted(absent)


def _invocation_label(item: MemoryOutput) -> str:
    return f"{item.task_id} audit {item.audit_round_num} round {item.round_num}"


def _attempt_count(event: JsonObject | None) -> int | None:
    attempt = event.get("attempt_count") if event else None
    return attempt if type(attempt) is int and attempt >= 1 else None


def _evidence_id(*parts: object) -> str:
    return "e-" + digest_payload(parts)[:24]


def _excerpt_sha256(excerpt: str) -> str:
    return hashlib.sha256(excerpt.encode()).hexdigest()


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
    receipt = _build_findings_supplement(origin, findings, content)
    return _with_references(receipt, text)


def _build_findings_supplement(
    origin: EvidenceReceipt, findings: VerifiedNodeArtifact, content: str
) -> EvidenceReceipt:
    excerpt = content[:RESULT_EXCERPT_CHARS]
    limits = [
        f"Findings from {origin.evidence_id}. This is the same invocation and provides no independent corroboration."
    ]
    if len(content) > len(excerpt):
        limits.append(f"Findings truncated after {RESULT_EXCERPT_CHARS} characters.")
    return origin.model_copy(
        update={
            "evidence_id": _evidence_id(
                origin.evidence_id, "findings", findings.sha256
            ),
            # Keep links and replacement authority bound to the original report.
            "provenance": (
                f"Verified against {findings.path.as_posix()} SHA256 {findings.sha256}.",
            ),
            "excerpt": excerpt,
            "excerpt_sha256": _excerpt_sha256(excerpt),
            "quote_reference_definitions": "",
            "qualifications": tuple(limits),
        }
    )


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

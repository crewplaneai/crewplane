"""Verify complete agent answers against their invocation history."""

import hashlib
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from crewplane.architecture.contracts import JsonObject
from crewplane.architecture.contracts.artifacts import (
    QuoteSpans,
    VerifiedNodeArtifact,
    review_raw_output_path,
)
from crewplane.architecture.safe_file_reads import read_contained_bytes
from crewplane.artifacts.failure_artifacts import is_synthetic_invocation_failure
from crewplane.artifacts.results.findings import (
    FindingsExtractionError,
    extract_findings_content,
)
from crewplane.artifacts.results.review_loop_status import ReviewLoopStatusEntry
from crewplane.core.execution_state import MemoryOutput, NodeState
from crewplane.core.memory.models import EvidenceReceipt, digest_payload
from crewplane.core.preflight.compiled_records import PreflightExecutionNode
from crewplane.core.review_contract import REQUIRED_EMPTY_SENTINEL, REVIEW_SECTIONS

from .outcomes import InvocationEvidence, ReviewEvidence
from .outputs import invocation_path, output_provider

SOURCE_BYTE_LIMIT = 16 * 1024 * 1024
_OMISSION_EXAMPLE_LIMIT = 3


class IncompleteEvidence(ValueError):
    """An accepted invocation cannot be supplied in full."""


def required_producers(
    stages_dir: Path,
    node: PreflightExecutionNode,
    invocations: InvocationEvidence,
    selected: tuple[ReviewLoopStatusEntry, ...],
) -> set[tuple[str, int | None, int, Path]]:
    """Identify current answers independently of retained node descriptors."""
    providers = {p.task_id: p for p in node.provider_records}
    required = {
        (
            entry.task_id,
            entry.producer_audit or entry.audit_round_num,
            entry.producer_round
            if entry.producer_round is not None
            else entry.round_num,
            entry.producer_file,
        )
        for entry in selected
    }
    for event in invocations.events:
        if (
            event["node_id"] != node.id
            or event["event_type"] != "invocation_finished"
            or event.get("output_extraction_status") not in (None, "success")
        ):
            continue
        provider = providers.get(str(event["task_id"]))
        if provider is None or (provider.provider, provider.role) != (
            event["provider"],
            event["role"],
        ):
            continue
        audit, number = event.get("audit_round_num"), event["round_num"]
        assert audit is None or isinstance(audit, int)
        assert isinstance(number, int)
        try:
            path = stages_dir / invocation_path(node, provider, audit, number)
        except ValueError:
            continue
        if event.get("output_file") not in (None, str(path)):
            continue
        if provider.role == "reviewer" and str(path) in invocations.empty_reviews:
            continue
        required.add((provider.task_id, audit, number, path))
    return required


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

        A missing or changed accepted answer prevents extraction.
        """
        history = self._ordered_history()
        counts = Counter(item.relative_path for item in history)
        required_sources = self._require_descriptors(history, counts)
        selected_sources = {entry.producer_file for entry in self.review.selected or ()}
        reviewers = {
            p.task_id for p in self.node.provider_records if p.role == "reviewer"
        }
        receipts: list[EvidenceReceipt] = []
        missing: dict[str, list[str]] = {}
        for item in history:
            receipt = self._collect_invocation(
                item, counts, bool(reviewers), findings, missing
            )
            source = self.stages_dir / item.relative_path
            if source in required_sources and (
                receipt is None or (source in selected_sources and not receipt.selected)
            ):
                raise IncompleteEvidence(
                    f"Incomplete invocation history for {self.node.id}: "
                    f"unverified producer {_invocation_label(item)}."
                )
            if receipt is not None:
                receipts.append(receipt)
        _record_missing_reviews(reviewers, receipts, missing)
        for reason, labels in missing.items():
            examples = ", ".join(labels[:_OMISSION_EXAMPLE_LIMIT])
            remaining = len(labels) - _OMISSION_EXAMPLE_LIMIT
            more = f" and {remaining} more" if remaining > 0 else ""
            omissions.append(f"{self.state.node_id}: {examples}{more}: {reason}.")
        return receipts

    def _ordered_history(self) -> list[MemoryOutput]:
        state = self.state
        if state.memory_outputs is None or state.omitted_memory_outputs:
            raise IncompleteEvidence(
                f"Incomplete invocation history for {state.node_id}."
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

    def _require_descriptors(
        self, history: list[MemoryOutput], counts: Counter[str]
    ) -> set[Path]:
        retained = {
            (
                item.task_id,
                item.audit_round_num,
                item.round_num,
                self.stages_dir / item.relative_path,
            )
            for item in history
            if counts[item.relative_path] == 1
        }
        # Checkpoint selections can refer to work published by a previous run.
        selected = () if self.state.resume_origin else self.review.selected or ()
        required = required_producers(
            self.stages_dir, self.node, self.invocations, selected
        )
        if required - retained:
            raise IncompleteEvidence(
                f"Incomplete invocation history for {self.node.id}."
            )
        return {path for _, _, _, path in required}

    def _collect_invocation(
        self,
        item: MemoryOutput,
        counts: Counter[str],
        review_requested: bool,
        findings: VerifiedNodeArtifact | None,
        missing: dict[str, list[str]],
    ) -> EvidenceReceipt | None:
        label = _invocation_label(item)
        try:
            event = self._terminal(item, counts)
            selected = self._selection(item, review_requested)
            if selected is not None and selected != item.selected:
                reason = f"{item.role} output unavailable due to selection mismatch"
                missing.setdefault(reason, []).append(label)
                return None
        except (ValueError, OSError) as exc:
            prefix = "selected " if item.selected else ""
            reason = f"{prefix}{item.role} output unavailable or invalid ({type(exc).__name__})"
            missing.setdefault(reason, []).append(label)
            return None

        try:
            receipt = self._agent_receipt(item, event, selected)
        except (ValueError, OSError) as exc:
            raise IncompleteEvidence(
                f"Incomplete answer for {self.node.id} {label}: {exc}"
            ) from exc
        if receipt is None:
            return None
        if findings is not None and selected and item.role == "executor":
            try:
                content = extract_findings_content(
                    receipt.excerpt, Path(receipt.source_locator)
                )
                if content.encode() not in findings.payload:
                    raise ValueError("Findings do not match the selected executor.")
            except (ValueError, FindingsExtractionError):
                missing.setdefault("findings attribution unavailable", []).append(label)
        return receipt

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

    def _verified_output(self, path: str, size: int, digest: str) -> str:
        if size > SOURCE_BYTE_LIMIT:
            raise ValueError("Oversized invocation.")
        data = read_contained_bytes(self.stages_dir, path, size)
        if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("Invocation bytes changed.")
        text = data.decode("utf-8")
        if not text.strip():
            raise ValueError("Empty invocation.")
        return text

    def _agent_receipt(
        self,
        item: MemoryOutput,
        event: JsonObject | None,
        selected: bool | None,
    ) -> EvidenceReceipt | None:
        path = Path(item.relative_path)
        text = self._verified_output(item.relative_path, item.size_bytes, item.sha256)
        if is_synthetic_invocation_failure(text):
            return None
        normalized = None
        spans = None
        digest = item.sha256
        if item.role == "reviewer":
            if item.raw_size_bytes is None or item.raw_sha256 is None:
                raise ValueError("Missing original reviewer publication.")
            normalized = text
            path = review_raw_output_path(path)
            digest = item.raw_sha256
            text = self._verified_output(path.as_posix(), item.raw_size_bytes, digest)
            spans = _review_spans(normalized, text)
        attempt = _attempt_count(event)
        return EvidenceReceipt(
            evidence_id=_evidence_id(
                self.state.run_id,
                self.state.run_key_name,
                self.node.id,
                item.task_id,
                item.audit_round_num,
                item.round_num,
                attempt,
                item.relative_path,
                item.sha256,
            ),
            attempt=attempt,
            source_locator=(self.stages_dir / path).as_posix(),
            source_sha256=digest,
            normalized_locator=(self.stages_dir / item.relative_path).as_posix()
            if normalized
            else None,
            normalized_sha256=item.sha256 if normalized else None,
            excerpt=text,
            quote_spans=spans,
            excerpt_sha256=digest,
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
    verified = {r.task_id for r in receipts if r.role == "reviewer" and r.selected}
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


def _review_spans(text: str, original: str) -> QuoteSpans:
    """Map each normalized section to one unambiguous verbatim passage."""
    spans: list[tuple[int, int]] = []
    start = 0
    markers = [f"## {name}\n" for _, name in REVIEW_SECTIONS] + ["---\nVERDICT: "]
    for marker, following in zip(markers, markers[1:], strict=False):
        if not text.startswith(marker, start):
            return ()
        start += len(marker)
        boundary = text.find("\n\n" + following, start)
        if boundary == -1:
            return ()
        body = text[start:boundary]
        # Plain-language blockers are normalized into a synthetic minor issue.
        if body == original.strip():
            return ()
        if body.strip() not in ("", REQUIRED_EMPTY_SENTINEL):
            offset = original.find(body)
            if offset >= 0 and offset == original.rfind(body):
                if spans and offset < spans[-1][1]:
                    return ()
                spans.append((offset, offset + len(body)))
        start = boundary + 2
    return tuple(spans)

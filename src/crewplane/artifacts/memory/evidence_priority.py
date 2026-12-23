"""Rank whole receipts for a bounded memory evidence packet."""

from __future__ import annotations

from enum import IntEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from crewplane.core.memory.models import EvidenceReceipt


class _Priority(IntEnum):
    FINAL_REVIEW = 0
    CORRECTION = 1
    CORRECTION_CHECK = 2
    RELATED_REVIEW = 3
    RELATED_WORK = 4
    SELECTED_OUTPUT = 5
    REVIEWED_WORK = 6
    OTHER_WORK = 7
    SUPPLEMENT_OR_METADATA = 8


def selection_order(evidence: tuple[EvidenceReceipt, ...]) -> list[int]:
    """Reserve final decisions first, preserving invocation order within each tier."""
    history = _ReceiptHistory(evidence)
    return sorted(range(len(evidence)), key=history.priority)


class _ReceiptHistory:
    def __init__(self, evidence: tuple[EvidenceReceipt, ...]) -> None:
        self.evidence = evidence
        self.reviewer_first = {item.node_id for item in evidence if item.round_num == 0}
        self.reviewed: set[str] = set()
        self.latest_review: dict[str, tuple[int | None, int | None]] = {}
        self.correction_index: dict[str, int] = {}
        self.primary_outputs: dict[tuple[str, str], int] = {}

        for index, item in enumerate(evidence):
            if item.role == "reviewer":
                self.reviewed.add(item.node_id)
                if item.kind == "agent_output":
                    self.latest_review[item.node_id] = (
                        item.audit_round_num,
                        item.round_num,
                    )
            if item.role == "executor" and self._selected_correction(item):
                self.correction_index[item.node_id] = index
            if item.kind == "agent_output":
                # A findings supplement shares the preceding report's verified source.
                self.primary_outputs.setdefault(
                    (item.node_id, item.source_locator), index
                )

    def _selected_correction(self, item: EvidenceReceipt) -> bool:
        return item.selected is True and (
            (item.round_num or 0) > 1 or item.node_id in self.reviewer_first
        )

    def priority(self, index: int) -> _Priority:
        item = self.evidence[index]
        if item.kind not in {"agent_output", "captured_check"}:
            return _Priority.SUPPLEMENT_OR_METADATA
        if item.kind == "agent_output":
            if self.primary_outputs[item.node_id, item.source_locator] != index:
                return _Priority.SUPPLEMENT_OR_METADATA
            # An invalid status cannot demote a possible final rebuttal.
            if item.role == "reviewer" and (
                item.selected
                or self.latest_review[item.node_id]
                == (item.audit_round_num, item.round_num)
            ):
                return _Priority.FINAL_REVIEW
        if self._selected_correction(item):
            if item.kind == "agent_output":
                return _Priority.CORRECTION
            return _Priority.CORRECTION_CHECK
        correction = self.correction_index.get(item.node_id)
        if correction is not None:
            if item.role == "reviewer":
                return _Priority.RELATED_REVIEW
            if item.kind == "captured_check" or index < correction:
                return _Priority.RELATED_WORK
        if item.node_id in self.reviewed:
            return _Priority.RELATED_WORK if item.selected else _Priority.REVIEWED_WORK
        if item.selected and item.kind == "agent_output":
            return _Priority.SELECTED_OUTPUT
        return _Priority.OTHER_WORK

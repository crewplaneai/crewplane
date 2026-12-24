from __future__ import annotations

import re
from typing import Literal

from markdown_it import MarkdownIt
from pydantic import Field, field_validator, model_validator

from crewplane.architecture.contracts.checks import (
    MAX_TARGETS,
    CheckObservation,
    target_digest,
)
from crewplane.version import SCHEMA_VERSION

from .lesson_comparison import LessonComparison
from .models import EvidenceReceipt, FrozenModel, Nonempty
from .packets import EvidencePacket

type LessonBasis = Literal["adopted_decision", "demonstrated_fix"]


class RequiredCheck(FrozenModel):
    answer_id: Nonempty
    target: Nonempty


class LessonProposal(FrozenModel):
    basis: LessonBasis
    required_checks: tuple[RequiredCheck, ...] = Field(
        default=(), max_length=MAX_TARGETS
    )
    title: Nonempty
    body: Nonempty
    tags: tuple[str, ...] = ()
    evidence_ids: tuple[str, ...] = ()
    comparison: LessonComparison

    @model_validator(mode="after")
    def validate_content(self) -> LessonProposal:
        if not self.title.strip() or "\n" in self.title or not self.body.strip():
            raise ValueError("A lesson requires a one-line title and a complete body.")
        if any(not tag.strip() for tag in self.tags):
            raise ValueError("Empty filing topic.")
        if len(set(self.evidence_ids)) != len(self.evidence_ids):
            raise ValueError("Evidence IDs must be unique.")
        return self


class CandidateDocument(FrozenModel):
    schema_version: str
    lessons: tuple[LessonProposal, ...] = Field(max_length=5)

    @field_validator("schema_version")
    @classmethod
    def validate_schema(cls, value: str) -> str:
        if value != SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported candidate schema; expected {SCHEMA_VERSION!r}."
            )
        return value


def validate_candidate_evidence(
    document: CandidateDocument, packet: EvidencePacket
) -> dict[str, EvidenceReceipt]:
    """Validate every citation, including proposals later filtered as unsupported."""
    available = packet.answers()
    for proposal in document.lessons:
        ids = set(proposal.evidence_ids)
        if not ids or not ids <= available.keys():
            raise ValueError(
                "Unknown or missing work evidence. Cite supplied answer IDs only."
            )
        authority = proposal.comparison.authority_evidence_id
        if authority is not None and authority not in ids:
            raise ValueError("Replacement authority must cite a supplied answer.")
        if any(check.answer_id not in ids for check in proposal.required_checks):
            raise ValueError("Each required check must cite a supporting answer.")
    return available


def _same_invocation(left: EvidenceReceipt, right: EvidenceReceipt) -> bool:
    return (
        left.node_id == right.node_id
        and left.task_id == right.task_id
        and left.role == right.role
        and left.round_num == right.round_num
        and left.audit_round_num == right.audit_round_num
        and left.attempt == right.attempt
    )


def _execution_phase(receipt: EvidenceReceipt) -> tuple[int, int, bool]:
    # Providers in the same phase can run concurrently.
    assert receipt.round_num is not None
    return receipt.audit_round_num or 0, receipt.round_num, receipt.role == "reviewer"


def _verified_check(
    required: RequiredCheck, answer: EvidenceReceipt, packet: EvidencePacket
) -> bool:
    """Bind one quoted target to a focused pass from the cited accepted attempt."""
    target = required.target
    if answer.attempt is None or not re.search(
        rf"(?<![\w./\\:-]){re.escape(target)}(?![\w/\\\[-]|\.\w|:\S)", answer.excerpt
    ):
        return False

    expected = target_digest(target)
    identities: set[str | None] = set()
    passed_at = blocked_at = 0
    for item in packet.evidence:
        if item.node_id != answer.node_id or item.kind not in {
            "agent_output",
            "captured_check",
        }:
            continue
        if _execution_phase(item) < _execution_phase(answer):
            continue
        if item.check_capture_incomplete:
            return False
        if item.kind != "captured_check":
            continue
        check = CheckObservation.model_validate_json(item.excerpt)
        matches = check.targets == (target,) or check.target_sha256 == expected
        same = _same_invocation(answer, item)
        if same and matches and (check.target_sha256 or not check.incomplete):
            identities.add(check.target_sha256)
        if check.result == "passed" and not check.skipped:
            if same and matches and not check.incomplete and check.passed == 1:
                passed_at = max(passed_at, check.ordinal)
            continue

        # A failed or skipped aggregate cannot rule out the cited test. Only
        # observations from one invocation have comparable sequence numbers.
        if not matches and check.target_sha256 is not None:
            continue
        if not same:
            return False
        blocked_at = max(blocked_at, check.ordinal)
    return len(identities) == 1 and passed_at > blocked_at


def unsupported_reason(
    proposal: LessonProposal,
    answers: dict[str, EvidenceReceipt],
    packet: EvidencePacket,
) -> str:
    """Keep unsupported proposals in the batch so disputed updates still block copies."""
    comparison = proposal.comparison
    if comparison.decision == "replace":
        try:
            comparison.replacement_evidence(
                comparison.section_ids[0],
                tuple(answers[key] for key in proposal.evidence_ids),
            )
        except ValueError:
            return "replacement_requires_contiguous_approval"
    if proposal.basis == "demonstrated_fix" and not proposal.required_checks:
        return "fix_requires_focused_verification"
    for check in proposal.required_checks:
        if not _verified_check(check, answers[check.answer_id], packet):
            return f"verification_required_for_{check.target}"
    return ""


def parse_candidates(markdown: str) -> CandidateDocument:
    blocks = [
        token.content
        for token in MarkdownIt("commonmark").parse(markdown)
        if token.type == "fence" and token.info.strip() == "crewplane-memory-candidates"
    ]
    if len(blocks) != 1:
        raise ValueError(
            "Expected exactly one fenced crewplane-memory-candidates JSON block."
        )
    return CandidateDocument.model_validate_json(blocks[0])

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, NamedTuple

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
type VerificationSource = Literal["independent", "agent_reported"]


class RequiredCheck(FrozenModel):
    """Cite a named test or an observed correction in the original answer."""

    answer_id: Nonempty
    target: Nonempty | None = None
    result_quote: str = ""


class EvidenceAssessment(NamedTuple):
    """Retain the source of support or the reason a proposal cannot be saved."""

    reason: str = ""
    source: VerificationSource | None = None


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


type _ExecutionPhase = tuple[int, int, bool]


def _execution_phase(receipt: EvidenceReceipt) -> _ExecutionPhase:
    # Providers in the same phase can run concurrently.
    assert receipt.round_num is not None
    return receipt.audit_round_num or 0, receipt.round_num, receipt.role == "reviewer"


@dataclass
class _SelectorHistory:
    """Keep each concurrent invocation's last result in the latest phase."""

    phase: _ExecutionPhase = (-1, 0, False)
    results: dict[tuple[str | None, int | None], tuple[int, bool]] = field(
        default_factory=dict
    )

    def record(self, item: EvidenceReceipt, ordinal: int, adverse: bool) -> None:
        phase = _execution_phase(item)
        if phase < self.phase:
            return
        if phase > self.phase:
            self.results.clear()
            self.phase = phase
        key = item.task_id, item.attempt
        self.results[key] = max(self.results.get(key, (0, False)), (ordinal, adverse))

    def unresolved(self) -> bool:
        return any(adverse for _, adverse in self.results.values())


def _blocking_targets(
    target: str, expected: str, project_root: Path | None
) -> tuple[set[str | None], str | None]:
    """Accept alternate references only as evidence against a claim."""
    # An aggregate without a digest cannot exclude this test.
    digests = {None, expected}
    parent = target.partition("[")[0]
    if parent != target:
        digests.add(target_digest(parent))

    selector = Path(target)
    if project_root is not None and selector.is_relative_to(project_root):
        relative = selector.relative_to(project_root).as_posix()
        digests.add(target_digest(relative.partition("[")[0]))
    elif selector.anchor:
        # Drop the external workspace path before stripping parameter IDs.
        _, _, member = target.partition("::")
        parent = member.partition("[")[0]
    name = parent.rsplit("::", 1)[-1]
    # A focused digest does not expose its enclosing module or class.
    if not name.startswith("test_") or not name.isidentifier():
        return digests, None
    file_path = Path(parent.partition("::")[0])
    if not file_path.suffix or ".." in file_path.parts:
        parent = name
    return digests, parent


def _test_support(
    target: str,
    answer: EvidenceReceipt,
    packet: EvidencePacket,
    project_root: Path | None,
) -> Literal["verified", "unavailable", "blocked"]:
    """Distinguish lost observations from invalid citations and adverse rechecks."""
    if not re.search(
        rf"(?<![\w./\\:-]){re.escape(target)}(?![\w/\\\[-]|\.\w|:\S)", answer.excerpt
    ):
        return "blocked"

    expected = target_digest(target)
    blocking_digests, blocking_name = _blocking_targets(target, expected, project_root)
    cited_phase = _execution_phase(answer)
    incomplete_phases = {
        _execution_phase(item)
        for item in packet.evidence
        if item.node_id == answer.node_id
        and item.kind == "agent_output"
        and item.check_capture_incomplete
    }
    incomplete = answer.attempt is None or any(
        phase >= cited_phase for phase in incomplete_phases
    )
    histories: defaultdict[str | None, _SelectorHistory] = defaultdict(_SelectorHistory)
    identities: set[str | None] = set()
    matching_passes: list[tuple[EvidenceReceipt, CheckObservation]] = []
    verified = False
    for item in packet.evidence:
        if item.node_id != answer.node_id or item.kind != "captured_check":
            continue
        check = CheckObservation.model_validate_json(item.excerpt)
        digest = check.target_sha256
        if (
            blocking_name is not None
            and check.targets != (blocking_name,)
            and digest not in blocking_digests
        ):
            continue

        phase = _execution_phase(item)
        same = _same_invocation(answer, item)
        matches = check.targets == (target,) or digest == expected
        if same and matches and (digest or not check.incomplete):
            identities.add(digest)

        if check.result != "passed" or check.skipped:
            if not same and phase >= cited_phase:
                return "blocked"
            histories[digest].record(item, check.ordinal, True)
            continue

        if check.incomplete or check.passed != 1:
            continue
        if same:
            if incomplete:
                continue
        elif phase == cited_phase or phase in incomplete_phases:
            continue
        if digest is not None:
            histories[digest].record(item, check.ordinal, False)
        if matches:
            matching_passes.append((item, check))
            verified = verified or same

    if len(identities) > 1:
        return "blocked"

    # A bare name may only acquire its test identity after earlier reviews.
    cited_digest = next(iter(identities), None)
    for item, check in matching_passes:
        if check.target_sha256 in (expected, cited_digest):
            histories[None].record(item, check.ordinal, False)

    if any(history.unresolved() for history in histories.values()):
        return "blocked"
    return "verified" if verified else "unavailable"


def assess_candidate(
    proposal: LessonProposal,
    answers: dict[str, EvidenceReceipt],
    packet: EvidencePacket,
    project_root: Path | None = None,
) -> EvidenceAssessment:
    """Keep disputed proposals in the batch so they still block matching edits."""
    comparison = proposal.comparison
    if comparison.decision == "replace":
        try:
            comparison.replacement_evidence(
                comparison.section_ids[0],
                tuple(answers[key] for key in proposal.evidence_ids),
            )
        except ValueError:
            return EvidenceAssessment("replacement_requires_contiguous_approval")

    fix = proposal.basis == "demonstrated_fix"
    if not proposal.required_checks:
        return EvidenceAssessment("fix_requires_evidence" if fix else "")

    allow_report = fix and comparison.decision == "compatible"
    source: VerificationSource = "independent"
    for check in proposal.required_checks:
        answer = answers[check.answer_id]
        quote = check.result_quote
        if quote and (not quote.strip() or not answer.contains_quote(quote)):
            return EvidenceAssessment("invalid_result_quote")
        support = (
            _test_support(check.target, answer, packet, project_root)
            if check.target is not None
            else "unavailable"
        )
        if support == "verified":
            continue
        if allow_report and support == "unavailable" and quote:
            source = "agent_reported"
            continue
        if check.target is None:
            return EvidenceAssessment(
                "fix_requires_evidence"
                if allow_report
                else "missing_verification_target"
            )
        return EvidenceAssessment(f"verification_required_for_{check.target}")
    return EvidenceAssessment(source=source)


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

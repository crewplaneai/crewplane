"""Validated per-run learning data shared by saving, recovery and reporting."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Self, TypedDict

from pydantic import Field, model_validator

from . import learning_match as _learning_match
from .generated_evidence import EVIDENCE_END, LESSON_END, LESSON_START
from .markdown import (
    MAX_EXPANDED_SECTION_BYTES,
    parse_markdown,
    reference_bindings,
    reference_definitions,
    reference_target,
)
from .markdown_delivery import evidence_destination, inline_evidence_links
from .models import Digest, EvidenceReceipt, FrozenModel, digest_payload
from .project import MEMORY_ROOT
from .settings import MemorySettings

if TYPE_CHECKING:
    from collections.abc import Mapping

    from .candidates import CandidateDocument, LessonProposal
    from .packets import EvidencePacket
    from .sections import MarkdownSection

find_duplicate_section = _learning_match.find_duplicate_section
has_standalone_scope = _learning_match.has_standalone_scope
lesson_assertion_meaning = _learning_match.lesson_assertion_meaning

_LESSON_QUOTE_CHARS = 2_000
_SHORTENED = "\n\nExcerpt shortened."
# Leave room for generated delimiters, the source heading and the recall header.
_LESSON_CONTENT_CHARS = MemorySettings().max_chars - 512


class LearningIdentity(FrozenModel):
    """Bind learning to a specific workflow run and attempt."""

    run_id: str = Field(min_length=1)
    artifact_key: str = Field(min_length=1)
    workflow_signature: Digest
    attempt_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class Proposal(FrozenModel):
    """A complete candidate lesson with its disposition and known locations."""

    proposal_id: Digest
    title: str
    markdown: str
    qualifications: tuple[str, ...]
    evidence: tuple[EvidenceReceipt, ...]
    intended_path: str
    actual_paths: tuple[str, ...] = ()
    topic: str | None = None
    disposition: Literal[
        "pending", "duplicate", "saved", "unsaved", "save_unconfirmed"
    ] = "pending"
    reason: str = ""
    duplicate_of: Digest | None = None

    @property
    def current_location_unconfirmed(self) -> bool:
        """Identify a confirmed save whose present path can no longer be established."""
        return (
            self.disposition == "saved"
            and self.reason == "current_location_unconfirmed"
        )

    @model_validator(mode="after")
    def validate_payload(self) -> Self:
        """Check Markdown size, confirmed save locations and duplicate link eligibility."""
        if len(self.markdown.encode()) > 32 * 1024 or not self.markdown.strip():
            raise ValueError(
                "Complete extracted lesson exceeds the Markdown byte limit or is empty."
            )
        if (
            self.disposition == "saved"
            and bool(self.actual_paths) == self.current_location_unconfirmed
        ):
            raise ValueError(
                "A confirmed save requires a location or an unconfirmed current location."
            )
        if self.duplicate_of is not None and self.disposition != "duplicate":
            raise ValueError("Only duplicates can refer to an earlier proposal.")
        return self


type _SaveStatus = Literal[
    "not_attempted",
    "unconfirmed",
    "partially_saved",
    "all_saved",
    "none_saved",
    "not_needed",
]


class LearningCounts(TypedDict):
    """Fixed learning-report counts and the aggregate saving status."""

    validated_extracted_count: int
    new_proposal_count: int | None
    duplicate_count: int
    saved_count: int
    unsaved_count: int
    unconfirmed_count: int
    manual_action_count: int
    new_review_items_emitted: int
    save_status: _SaveStatus


class LearningOutcome(FrozenModel):
    """A run's extraction, saving, organization and report-delivery record."""

    identity: LearningIdentity
    summary_path: str
    receipt_path: str
    extraction_status: Literal["skipped", "succeeded", "failed"]
    extraction_reason_code: str
    extraction_reason: str
    child_artifact: str | None = None
    baseline_id: Digest | None = None
    proposals: tuple[Proposal, ...] = Field(default=(), max_length=5)
    organization_status: Literal[
        "not_needed", "succeeded", "deferred", "failed", "unconfirmed"
    ] = "not_needed"
    organization_reason: str = ""
    index_status: Literal["deferred", "current", "lexical_fallback", "failed"] = (
        "deferred"
    )
    report_status: Literal["prepared", "finalized", "partial", "failed"] = "prepared"
    receipt_delivery: Literal["pending", "prepared", "finalized", "failed"] = "pending"
    summary_delivery: Literal["pending", "prepared", "finalized", "failed"] = "pending"
    prepared_copies: tuple[Literal["receipt", "summary", "terminal"], ...] = ()
    delivery_errors: tuple[str, ...] = ()
    delivery_revision: int = Field(default=0, ge=0)
    terminal_delivery: Literal["unavailable", "emitted", "failed"] = "unavailable"

    @model_validator(mode="after")
    def validate_outcome(self) -> Self:
        """Enforce extraction/report state and require links to earlier proposals."""
        if self.extraction_status != "succeeded" and self.proposals:
            raise ValueError("Incomplete extraction cannot publish proposals.")
        if self.report_status != "prepared" and any(
            p.disposition == "pending" for p in self.proposals
        ):
            raise ValueError("A final report cannot contain pending proposals.")
        earlier: set[str] = set()
        for proposal in self.proposals:
            if proposal.proposal_id in earlier:
                raise ValueError("Duplicate proposal identity.")
            if (
                proposal.duplicate_of is not None
                and proposal.duplicate_of not in earlier
            ):
                raise ValueError("A duplicate must refer to an earlier proposal.")
            earlier.add(proposal.proposal_id)
        return self

    def with_duplicate_locations(self) -> Self:
        """Copy known locations from earlier saved proposals to their duplicates."""
        saved = {
            p.proposal_id: p.actual_paths
            for p in self.proposals
            if p.disposition == "saved"
        }
        return self.model_copy(
            update={
                "proposals": tuple(
                    p.model_copy(update={"actual_paths": saved.get(p.duplicate_of, ())})
                    if p.duplicate_of is not None
                    else p
                    for p in self.proposals
                )
            }
        )

    def counts(self) -> LearningCounts:
        """Count duplicates, new proposals and saves without conflating skipped and zero-new."""
        states = [p.disposition for p in self.proposals]
        saved, unsaved, uncertain, duplicates = (
            states.count(state)
            for state in ("saved", "unsaved", "save_unconfirmed", "duplicate")
        )
        total = (
            len(states) - duplicates if self.extraction_status == "succeeded" else None
        )
        exposed = (
            bool({"summary", "terminal"}.intersection(self.prepared_copies))
            or self.terminal_delivery == "emitted"
            or self.summary_delivery
            in {
                "prepared",
                "finalized",
            }
        )
        saving: _SaveStatus
        if "pending" in states:
            saving = "not_attempted"
        elif uncertain:
            saving = "unconfirmed"
        elif saved:
            saving = "partially_saved" if unsaved else "all_saved"
        else:
            saving = "none_saved" if unsaved else "not_needed"
        return {
            "validated_extracted_count": len(states),
            "new_proposal_count": total,
            "duplicate_count": duplicates,
            "saved_count": saved,
            "unsaved_count": unsaved,
            "unconfirmed_count": uncertain,
            "manual_action_count": unsaved + uncertain,
            "new_review_items_emitted": (total or 0) if exposed else 0,
            "save_status": saving,
        }

    def payload(self) -> dict[str, object]:
        """Serialize a receipt, omitting a zero revision and absent duplicate links."""
        exclude: dict[str, bool | dict[int, set[str]]] = {
            "proposals": {
                index: {"duplicate_of"}
                for index, proposal in enumerate(self.proposals)
                if proposal.duplicate_of is None
            }
        }
        if not self.delivery_revision:
            exclude["delivery_revision"] = True
        payload = self.model_dump(mode="json", exclude=exclude)
        return {**payload, **self.counts()}


def _quoted_evidence(item: EvidenceReceipt, target: Path) -> str:
    quote = item.quote
    if "[" in quote or "<" in quote:
        source = item.source_locator
        destination = (
            target.as_posix()
            if Path(source).is_absolute()
            else f"{MEMORY_ROOT}/{target.name}"
        )
        env: dict[str, object] = {}
        if item.quote_reference_definitions or "]:" in quote:
            parse_markdown(f"{item.quote_reference_definitions}\n\n{quote}", env)
        definitions = reference_definitions(env)
        _, rendered = inline_evidence_links(
            source, quote, definitions, MAX_EXPANDED_SECTION_BYTES, destination
        )
        # The lesson can use a reference defined only in its source report.
        bindings = []
        for label, ref in definitions.items():
            href = evidence_destination(source, ref["href"], destination)
            bindings.append(f"[{label}]: {reference_target(href, ref['title'])}")
        quote = "\n\n".join(filter(None, (rendered, "\n".join(bindings))))
    return "\n".join("> " + line for line in quote.splitlines())


def _shorten_quote(quote: str, limit: int, assertion: str) -> str:
    if len(quote) <= limit:
        return quote
    required_links = ""
    # A shortened report can contain a link definition used by the lesson itself.
    if "[" in assertion and "]:" in quote:
        env: dict[str, object] = {}
        parse_markdown(quote, env)
        definitions = reference_definitions(env)
        bindings = dict.fromkeys(
            f"> [{label}]: {reference_target(href, title)}"
            for _, label, href, title in reference_bindings(
                assertion, inherited=definitions
            )
            if label in definitions
        )
        if bindings:
            required_links = "\n".join(bindings) + "\n>\n"
    preview = quote[: max(0, limit - len(required_links))]
    if preview and not preview.endswith("\n") and quote[len(preview)] != "\n":
        # A cut through a destination must not create a valid reference definition.
        preview += " …"
    return required_links + preview + _SHORTENED


def _lesson_evidence(
    evidence: tuple[EvidenceReceipt, ...],
    assertion: str,
    context_chars: int,
    target: Path,
) -> str:
    citations = [
        (
            f"{item.source_locator} ({item.evidence_id}, {item.source_sha256})\n",
            _quoted_evidence(item, target),
            "\n" + "\n".join("- " + entry for entry in item.provenance),
        )
        for item in evidence
    ]
    available = (
        _LESSON_CONTENT_CHARS
        - len(assertion)
        - context_chars
        - sum(
            len(source) + len(provenance) + len(_SHORTENED) + 2
            for source, _, provenance in citations
        )
    )
    limit = _LESSON_QUOTE_CHARS
    # When mandatory content already uses the budget, keep evidence for the report.
    if available >= len(citations):
        limit = min(limit, available)
    if sum(len(quote) for _, quote, _ in citations) > limit:
        limit //= len(citations)
    return "\n\n".join(
        source + _shorten_quote(quote, limit, assertion) + provenance
        for source, quote, provenance in citations
    )


@dataclass(frozen=True)
class _RenderedCandidate:
    markdown: str
    heading: str
    qualifications: tuple[str, ...]
    evidence: tuple[EvidenceReceipt, ...]
    topic: str | None


def _render_candidate(
    candidate: LessonProposal,
    packet: EvidencePacket,
    evidence_by_id: dict[str, EvidenceReceipt],
    target: Path,
) -> _RenderedCandidate:
    if (
        not candidate.evidence_ids
        or not set(candidate.evidence_ids) <= evidence_by_id.keys()
    ):
        raise ValueError("Unknown or missing evidence reference.")
    if (
        "\n" in candidate.title
        or not candidate.title.strip()
        or not candidate.body.strip()
    ):
        raise ValueError("Incomplete candidate title or body.")
    evidence = tuple(evidence_by_id[key] for key in candidate.evidence_ids)
    qualifications = tuple(
        dict.fromkeys(
            (
                *candidate.qualifications,
                *packet.qualifications,
                *(q for item in evidence for q in item.qualifications),
            )
        )
    )
    assertion = f"## {candidate.title}\n\n{LESSON_START}\n\n{candidate.body}"
    if candidate.qualifications:
        assertion += "\n\n" + "\n".join("- " + q for q in candidate.qualifications)
    topic = candidate.tags[0] if candidate.tags else None
    topic_line = f"\n\nTopic: {topic}" if topic else ""
    limits = "\n".join(
        "- " + item for item in qualifications if item not in candidate.qualifications
    )
    excerpts = _lesson_evidence(
        evidence, assertion, len(limits) + len(topic_line), target
    )
    evidence_text = f"Evidence:\n{limits}\n\n{excerpts.strip()}{topic_line}"
    evidence_text = evidence_text.replace("\r\n", "\n").replace("\r", "\n")
    evidence_hash = hashlib.sha256(evidence_text.encode()).hexdigest()
    markdown = (
        f"{assertion}\n\n<!-- crewplane:evidence {evidence_hash} -->\n"
        f"{evidence_text}\n{EVIDENCE_END}\n\n{LESSON_END}"
    )
    return _RenderedCandidate(
        markdown, assertion.split("\n", 1)[0], qualifications, evidence, topic
    )


@dataclass(frozen=True)
class _CandidateDecision:
    disposition: Literal["duplicate", "unsaved", "pending"]
    reason: str = ""
    duplicate_path: str | None = None
    duplicate_of: Digest | None = None


def _decide_candidate(
    candidate: LessonProposal,
    rendered: _RenderedCandidate,
    sections: tuple[MarkdownSection, ...],
    proposals: list[Proposal],
    target_source: str,
    root_aliases: Mapping[str, str] | None,
) -> _CandidateDecision:
    substantive = lesson_assertion_meaning(
        target_source, rendered.markdown, root_aliases
    )
    duplicate = find_duplicate_section(
        sections, rendered.heading, substantive, rendered.topic, root_aliases
    )
    # Duplicates add no assertion beyond the canonical section or earlier proposal.
    prior_assertions = tuple(p for p in proposals if p.disposition != "duplicate")
    prior = next(
        (
            p
            for p in prior_assertions
            if _learning_match.topics_overlap(rendered.topic, p.topic)
            and lesson_assertion_meaning(target_source, p.markdown, root_aliases)
            == substantive
        ),
        None,
    )
    title = _learning_match.comparison_title(candidate.title).casefold()
    conflict = (
        candidate.conflicts_with_current_memory
        or any(
            s.headings
            and _learning_match.comparison_title(s.headings[-1]).casefold() == title
            and _learning_match.topics_overlap(
                rendered.topic, _learning_match.section_topic(s)
            )
            for s in sections
        )
        or any(
            _learning_match.comparison_title(p.title).casefold() == title
            and _learning_match.topics_overlap(rendered.topic, p.topic)
            for p in prior_assertions
        )
    )
    if duplicate:
        return _CandidateDecision(
            "duplicate", "already_present", duplicate_path=duplicate.path
        )
    if prior:
        return _CandidateDecision(
            "duplicate", "duplicate_proposal", duplicate_of=prior.proposal_id
        )
    if conflict:
        return _CandidateDecision("unsaved", "conflicting_current_memory")
    return _CandidateDecision("pending")


def classify_candidates(
    document: CandidateDocument,
    packet: EvidencePacket,
    sections: tuple[MarkdownSection, ...],
    target: Path,
    identity: LearningIdentity,
    root_aliases: Mapping[str, str] | None = None,
) -> tuple[Proposal, ...]:
    """Validate and classify lessons in document order using retained evidence."""
    evidence_by_id = {item.evidence_id: item for item in packet.evidence}
    target_source = target.name
    proposals: list[Proposal] = []
    for index, candidate in enumerate(document.lessons):
        rendered = _render_candidate(candidate, packet, evidence_by_id, target)
        decision = _decide_candidate(
            candidate, rendered, sections, proposals, target_source, root_aliases
        )
        proposals.append(
            Proposal(
                proposal_id=digest_payload(
                    (
                        identity.artifact_key,
                        identity.workflow_signature,
                        index,
                        rendered.markdown,
                    )
                ),
                title=candidate.title,
                markdown=rendered.markdown,
                qualifications=rendered.qualifications,
                evidence=rendered.evidence,
                intended_path=str(target),
                actual_paths=(str(target.parent / decision.duplicate_path),)
                if decision.duplicate_path is not None
                else (),
                topic=rendered.topic,
                disposition=decision.disposition,
                duplicate_of=decision.duplicate_of,
                reason=decision.reason,
            )
        )
    return tuple(proposals)

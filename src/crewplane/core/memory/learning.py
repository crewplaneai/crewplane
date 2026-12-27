"""Validated per-run learning data shared by saving, recovery and reporting."""

from __future__ import annotations

from pathlib import Path
from typing import Literal, Self, TypedDict

from pydantic import Field, model_validator

from .candidates import LessonBasis, RequiredCheck, VerificationSource
from .lesson_comparison import (
    LessonComparison,
    PreparedWrite,
    SectionRevision,
)
from .lesson_matcher import LessonMatcher
from .models import Digest, EvidenceBinding, FrozenModel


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
    evidence: tuple[EvidenceBinding, ...]
    basis: LessonBasis = "adopted_decision"
    required_checks: tuple[RequiredCheck, ...] = ()
    verification: VerificationSource | None = None
    intended_path: str
    actual_paths: tuple[str, ...] = ()
    topic: str | None = None
    disposition: Literal[
        "pending", "duplicate", "saved", "unsaved", "save_unconfirmed"
    ] = "pending"
    reason: str = ""
    duplicate_of: Digest | None = None
    operation: Literal["add", "update"] = "add"
    comparison: LessonComparison = LessonComparison(decision="compatible")
    target: SectionRevision | None = None
    permission_id: Digest | None = None
    conflicting_sections: tuple[SectionRevision, ...] = ()
    equivalent_section_digest: Digest | None = None
    verification_group_id: Digest | None = None
    last_confirmed_paths: tuple[str, ...] = ()
    organized_markdown: str | None = None

    @property
    def source_path(self) -> str:
        """Relative source for interpreting links in the extracted proposal."""
        return self.target.path if self.target else Path(self.intended_path).name

    def unsaved(self, reason: str) -> Self:
        return self.model_copy(update={"disposition": "unsaved", "reason": reason})

    def already_present(self, path: str, equivalent_digest: str | None = None) -> Self:
        return self.model_copy(
            update={
                "disposition": "duplicate",
                "reason": "already_present",
                "actual_paths": (path,),
                "equivalent_section_digest": equivalent_digest,
            }
        )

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
        if self.operation == "update" and self.target is None:
            raise ValueError("An update requires an exact replacement section.")
        if self.operation == "add" and (
            self.target is not None or self.permission_id is not None
        ):
            raise ValueError("An add cannot carry replacement permission.")
        if self.duplicate_of is not None and self.disposition != "duplicate":
            raise ValueError("Only duplicates can refer to another proposal.")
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

    validated_extracted_count: int | None
    new_proposal_count: int | None
    duplicate_count: int
    saved_count: int
    added_count: int
    updated_count: int
    unsaved_count: int
    unconfirmed_count: int
    manual_action_count: int
    new_review_items_emitted: int
    save_status: _SaveStatus


type PermissionIssue = Literal[
    "unavailable",
    "revocation_failed",
    "grant_failed",
    "grant_unconfirmed",
    "grant_sync_failed",
    "interrupted",
    "capacity_limit",
]


class LearningOutcome(FrozenModel):
    """A run's extraction, saving, organization and report-delivery record."""

    format_version: Literal[2] = 2
    identity: LearningIdentity
    summary_path: str
    receipt_path: str
    extraction_status: Literal["skipped", "succeeded", "failed"]
    extraction_reason_code: str
    extraction_reason: str
    evidence_omissions: tuple[str, ...] = ()
    child_artifact: str | None = None
    reevaluation_artifact: str | None = None
    reevaluation_failure: str = ""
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
    preparation_revision: int = Field(default=0, ge=0, le=1)
    writes: tuple[PreparedWrite, ...] = ()
    permission_issue: PermissionIssue | None = None
    permission_retirement_failed: bool = False
    interrupted_replacements: tuple[Digest, ...] = Field(default=(), max_length=5)

    @model_validator(mode="after")
    def validate_outcome(self) -> Self:
        """Enforce extraction/report state and require links to primary proposals."""
        if self.extraction_status != "succeeded" and self.proposals:
            raise ValueError("Incomplete extraction cannot publish proposals.")
        if self.report_status != "prepared" and any(
            p.disposition == "pending" for p in self.proposals
        ):
            raise ValueError("A final report cannot contain pending proposals.")
        by_id = {p.proposal_id: p for p in self.proposals}
        interrupted = set(self.interrupted_replacements)
        updates = {p.proposal_id for p in self.proposals if p.operation == "update"}
        if (
            len(interrupted) != len(self.interrupted_replacements)
            or not interrupted <= updates
        ):
            raise ValueError("Interrupted replacements must identify distinct updates.")
        if len(by_id) != len(self.proposals):
            raise ValueError("Duplicate proposal identity.")
        for proposal in self.proposals:
            if proposal.duplicate_of is None:
                continue
            primary = by_id.get(proposal.duplicate_of)
            if primary is None:
                raise ValueError(
                    "A duplicate must refer to a proposal in the same receipt."
                )
            if primary.disposition == "duplicate":
                raise ValueError("Duplicate chains are not permitted.")
        written_ids = [key for write in self.writes for key in write.proposal_ids]
        if (
            len(written_ids) != len(set(written_ids))
            or not set(written_ids) <= by_id.keys()
        ):
            raise ValueError(
                "Prepared writes must identify distinct validated proposals."
            )
        return self

    def with_duplicate_locations(self, matcher: LessonMatcher | None = None) -> Self:
        """Only matching complete advice can inherit a primary's location."""
        matcher = matcher or LessonMatcher(())
        owners = {p.proposal_id: p for p in self.proposals}
        linked = []
        for proposal in self.proposals:
            owner = owners.get(proposal.duplicate_of or "")
            if owner is not None:
                paths: tuple[str, ...] = ()
                if owner.actual_paths and owner.disposition in {"saved", "duplicate"}:
                    key = matcher.proposal_key(proposal.source_path, proposal.markdown)
                    if key is not None and key == matcher.proposal_key(
                        owner.source_path, owner.markdown
                    ):
                        paths = owner.actual_paths
                proposal = proposal.model_copy(
                    update={
                        "actual_paths": paths,
                        "duplicate_of": None
                        if owner.disposition == "duplicate"
                        else owner.proposal_id,
                    }
                )
            linked.append(proposal)
        return self.model_copy(update={"proposals": tuple(linked)})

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
            "validated_extracted_count": len(states)
            if self.extraction_status == "succeeded"
            else None,
            "new_proposal_count": total,
            "duplicate_count": duplicates,
            "saved_count": saved,
            "added_count": sum(
                p.disposition == "saved" and p.operation == "add"
                for p in self.proposals
            ),
            "updated_count": sum(
                p.disposition == "saved" and p.operation == "update"
                for p in self.proposals
            ),
            "unsaved_count": unsaved,
            "unconfirmed_count": uncertain,
            "manual_action_count": unsaved + uncertain,
            "new_review_items_emitted": (total or 0) if exposed else 0,
            "save_status": saving,
        }

    def payload(self) -> dict[str, object]:
        """Omit absent evidence and delivery fields so retained receipts round-trip."""
        exclude: dict[str, bool | dict[int, set[str]]] = {
            "proposals": {
                index: {
                    field
                    for field in (
                        "duplicate_of",
                        "equivalent_section_digest",
                        "verification_group_id",
                        "verification",
                    )
                    if getattr(proposal, field) is None
                }
                for index, proposal in enumerate(self.proposals)
            }
        }
        if not self.permission_retirement_failed:
            exclude["permission_retirement_failed"] = True
        if not self.interrupted_replacements:
            exclude["interrupted_replacements"] = True
        if not self.delivery_revision:
            exclude["delivery_revision"] = True
        payload = self.model_dump(mode="json", exclude=exclude)
        for proposal in payload["proposals"]:
            for check in proposal["required_checks"]:
                if not check["result_quote"]:
                    del check["result_quote"]
        return {**payload, **self.counts()}

"""Revision-bound comparison data; semantic decisions never confer write authority."""

from typing import Literal, Self

from pydantic import model_validator

from .models import (
    Digest,
    EvidenceBinding,
    EvidenceReceipt,
    FrozenModel,
    Nonempty,
    digest_payload,
)
from .project import canonical_markdown
from .sections import MarkdownSection


class LessonComparison(FrozenModel):
    decision: Literal["compatible", "equivalent", "replace", "unsupported", "conflict"]
    section_ids: tuple[Digest, ...] = ()
    authority_evidence_id: str | None = None
    authority_quote: str = ""
    explanation: str = ""
    missing_decision: str = ""

    @model_validator(mode="after")
    def validate_decision(self) -> Self:
        if len(set(self.section_ids)) != len(self.section_ids):
            raise ValueError("Current section references must be unique.")
        if (
            self.decision in {"equivalent", "replace", "conflict"}
            and not self.section_ids
        ):
            raise ValueError("This comparison requires a current section reference.")
        if self.decision == "replace" and (
            len(self.section_ids) != 1
            or not self.authority_evidence_id
            or not self.authority_quote.strip()
        ):
            raise ValueError(
                "Replacement requires one target and an exact retained decision quote."
            )
        if self.decision != "replace" and (
            self.authority_evidence_id is not None or self.authority_quote
        ):
            raise ValueError("Only replacements may specify an authority ID or quote.")
        if self.decision == "conflict" and (
            not self.explanation.strip() or not self.missing_decision.strip()
        ):
            raise ValueError(
                "A conflict requires an explanation and the missing decision."
            )
        return self

    def authority[T: EvidenceBinding](
        self, section_id: str, evidence: tuple[T, ...]
    ) -> T:
        if self.decision != "replace" or self.section_ids != (section_id,):
            raise ValueError("Replacement decision does not match the target.")
        for item in evidence:
            if item.evidence_id == self.authority_evidence_id:
                return item
        raise ValueError("Replacement authority must cite an answer.")

    def replacement_evidence(
        self, section_id: str, evidence: tuple[EvidenceReceipt, ...]
    ) -> EvidenceReceipt:
        item = self.authority(section_id, evidence)
        if not item.contains_quote(self.authority_quote):
            raise ValueError(
                "Replacement authority does not match retained source evidence."
            )
        return item


def revision_digest(section: MarkdownSection) -> str:
    """Identify the exact authored revision independently of its line number."""
    return digest_payload(
        (
            section.markdown,
            section.scope,
            section.headings,
            section.context_digest,
            section.references,
        )
    )


class SectionRevision(FrozenModel):
    section_id: Digest
    path: Nonempty
    line: int
    headings: tuple[str, ...]
    markdown: Nonempty
    scope: str
    references: str
    content_digest: Digest
    location_unconfirmed: bool = False

    @classmethod
    def capture(cls, section: MarkdownSection) -> Self:
        return cls(
            section_id=section.identity,
            path=section.path,
            line=section.line,
            headings=section.headings,
            markdown=section.markdown,
            scope=section.scope,
            references=section.references,
            content_digest=digest_payload(section.content),
        )

    @model_validator(mode="after")
    def validate_reference(self) -> Self:
        content = "\n\n".join(
            p for p in (self.scope, self.markdown, self.references) if p
        )
        if (
            not canonical_markdown(self.path)
            or self.line < 1
            or digest_payload(content) != self.content_digest
        ):
            raise ValueError("Invalid section revision.")
        if (
            digest_payload((self.path, self.line, self.headings, content))
            != self.section_id
        ):
            raise ValueError("Section identity does not match its complete revision.")
        return self


class PreparedWrite(FrozenModel):
    path: Nonempty
    before: Digest | None
    after: Digest
    proposal_ids: tuple[Digest, ...]

    @model_validator(mode="after")
    def validate_write(self) -> Self:
        if (
            not canonical_markdown(self.path)
            or not self.proposal_ids
            or len(set(self.proposal_ids)) != len(self.proposal_ids)
        ):
            raise ValueError("Invalid prepared publication.")
        return self

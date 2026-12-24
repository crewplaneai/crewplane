from __future__ import annotations

import hashlib
import json
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from crewplane.architecture.contracts.artifacts import QuoteSpans
from crewplane.architecture.contracts.checks import CheckObservation

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Nonempty = Annotated[str, Field(min_length=1)]
PARTIAL_VERIFICATION = (
    "Verify this guidance independently because a contributing invocation failed."
)


def digest_payload(payload: object) -> str:
    return hashlib.sha256(
        json.dumps(
            payload,
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()


class FrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class EvidenceBinding(FrozenModel):
    """Source identity and authority boundaries retained in each proposal."""

    evidence_id: Nonempty
    kind: Literal[
        "agent_output", "framework_outcome", "provider_process", "captured_check"
    ]
    source_locator: Nonempty
    source_sha256: Digest
    quote_spans: QuoteSpans | None = None
    node_id: Nonempty
    task_id: Nonempty | None = None
    normalized_locator: Nonempty | None = None
    normalized_sha256: Digest | None = None

    def contains_passage(self, text: str, quote: str) -> bool:
        if self.kind != "agent_output" or not quote:
            return False
        if self.quote_spans is None:
            return quote in text
        return any(quote in text[start:end] for start, end in self.quote_spans)


class EvidenceReceipt(EvidenceBinding):
    """Complete verified answer or host observation."""

    excerpt: str
    excerpt_sha256: Digest
    observed_at: Nonempty
    captured_at: Nonempty
    run_id: Nonempty
    role: Literal["executor", "reviewer"] | None = None
    audit_round_num: int | None = Field(default=None, strict=True, ge=1)
    round_num: int | None = Field(default=None, strict=True, ge=0)
    attempt: int | None = Field(default=None, strict=True, gt=0)
    selected: bool | None = Field(default=None, strict=True)
    check_capture_incomplete: bool = Field(default=False, strict=True)
    qualifications: tuple[str, ...] = ()
    provenance: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_excerpt(self) -> EvidenceReceipt:
        if (
            hashlib.sha256(self.excerpt.encode("utf-8")).hexdigest()
            != self.excerpt_sha256
        ):
            raise ValueError(
                "Retained evidence excerpt digest does not match its bytes."
            )
        if self.kind in {"agent_output", "captured_check"} and (
            not self.task_id or not self.role or self.round_num is None
        ):
            raise ValueError(
                "Work evidence must identify the task, role and invocation round."
            )
        if self.kind == "captured_check":
            check = CheckObservation.model_validate_json(self.excerpt)
            if (
                self.excerpt != check.model_dump_json()
                or self.attempt != check.attempt
                or self.quote_spans != ()
            ):
                raise ValueError(
                    "Checks require a normalized observation and no approval spans."
                )
        previous_end = 0
        for start, end in self.quote_spans or ():
            if not previous_end <= start < end <= len(self.excerpt):
                raise ValueError(
                    "Report quote spans must lie in order within the verified excerpt."
                )
            previous_end = end
        return self

    @property
    def quote(self) -> str:
        if self.quote_spans is None:
            return self.excerpt
        return "\n\n".join(self.excerpt[start:end] for start, end in self.quote_spans)

    def contains_quote(self, quote: str) -> bool:
        """Check that the quote occurs in one contiguous, quotable source span."""
        return self.contains_passage(self.excerpt, quote)

    def binding(self) -> EvidenceBinding:
        return EvidenceBinding.model_validate(
            self.model_dump(include=set(EvidenceBinding.model_fields))
        )

    def semantic_payload(self) -> dict[str, object]:
        return self.model_dump(mode="json", exclude={"observed_at", "captured_at"})

from __future__ import annotations

import hashlib
import json
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from crewplane.architecture.contracts.artifacts import QuoteSpans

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


class EvidenceReceipt(FrozenModel):
    evidence_id: Nonempty
    kind: Literal[
        "agent_output", "framework_outcome", "provider_process", "captured_check"
    ]
    source_locator: Nonempty
    source_sha256: Digest
    excerpt: str
    quote_spans: QuoteSpans | None = None
    quote_reference_definitions: str = ""
    excerpt_sha256: Digest
    observed_at: Nonempty
    captured_at: Nonempty
    run_id: Nonempty
    node_id: Nonempty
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
        if not quote:
            return False
        if self.quote_spans is None:
            return quote in self.excerpt
        return any(quote in self.excerpt[start:end] for start, end in self.quote_spans)

    def semantic_payload(self) -> dict[str, object]:
        return self.model_dump(mode="json", exclude={"observed_at", "captured_at"})

"""Frozen role selections and the exact rendered Markdown contract."""

import json
from collections.abc import Iterable
from typing import Literal, Self

from pydantic import (
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from .models import Digest, FrozenModel
from .query import MemoryQuery, build_query
from .scoring import NumericalIdentity, TokenOmission
from .sections import MarkdownSection

HEADER = (
    "\n\n--- Project memory: historical evidence ---\n"
    "Check against the current task and files.\n"
    "Relative links are rebased to `.crewplane/memory/`.\n"
)
FOOTER = "\n--- End project memory ---\n"


def lesson_input(key: str, section: MarkdownSection) -> str:
    """Serialize one complete lesson for the recall or extraction workflow."""
    return json.dumps(
        {"section_id": key, "path": section.path, "content": section.content},
        ensure_ascii=False,
        separators=(",", ":"),
    )


def complete_lesson_inputs(
    sections: Iterable[tuple[str, MarkdownSection]], limit: int
) -> str | None:
    """Stop building the full collection as soon as shortlisting is needed."""
    entries: list[str] = []
    remaining = limit - 2
    for key, section in sections:
        entry = lesson_input(key, section)
        remaining -= len(entry) + bool(entries)
        if remaining < 0:
            return None
        entries.append(entry)
    return "[" + ",".join(entries) + "]"


def render_sections(sections: tuple[MarkdownSection, ...]) -> str:
    if not sections:
        return ""
    return (
        HEADER
        + "\n\n".join(
            f"Source: .crewplane/memory/{section.path}:{section.line}\n"
            + (section.content if section.delivery is None else section.delivery)
            for section in sections
        )
        + FOOTER
    )


class CandidateRank(FrozenModel):
    section_id: Digest
    lexical: int | None = Field(default=None, ge=1, le=30)
    semantic: int | None = Field(default=None, ge=1, le=30)
    identifier: bool = False
    rerank_omission: TokenOmission | None = None
    rerank_cap_excluded: Literal[True] | None = None

    @model_serializer(mode="wrap")
    def serialize_rank(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, object]:
        payload: dict[str, object] = handler(self)
        if self.rerank_omission is None:
            payload.pop("rerank_omission", None)
        if not self.rerank_cap_excluded:
            payload.pop("rerank_cap_excluded", None)
        return payload


class MemorySelection(FrozenModel):
    item_index: int | None = Field(default=None, ge=0, strict=True)
    node_id: str
    role: Literal["executor", "reviewer"]
    query: MemoryQuery
    max_records: int = Field(gt=0)
    max_chars: int = Field(gt=0)
    append_after_fragment_count: int = Field(ge=0)
    snapshot_id: Digest
    policy: Literal["markdown-sections-v2"] = "markdown-sections-v2"
    memory_status: Literal["available", "unavailable"]
    retrieval_mode: Literal["none", "model", "lexical", "hybrid", "hybrid_reranked"]
    lexical_engine: Literal["memory", "fts5"]
    diagnostic: str = ""
    numerical_identity: NumericalIdentity | None = None
    selected: tuple[MarkdownSection, ...] = ()
    rendered: str = ""
    ranks: tuple[CandidateRank, ...] = ()
    rejected: tuple[str, ...] = ()
    duplicates: tuple[str, ...] = ()
    budget_exclusions: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_selection(self) -> Self:
        if (
            self.query.semantic_payload()
            != build_query(self.query.contributions).semantic_payload()
        ):
            raise ValueError("Memory query differs from its frozen inputs.")
        numerical = self.retrieval_mode in {"hybrid", "hybrid_reranked"}
        if numerical != (self.numerical_identity is not None):
            raise ValueError(
                "Numerical identity differs from the recorded retrieval mode."
            )
        if (
            len(self.selected) > min(5, self.max_records)
            or len(self.rendered) > self.max_chars
            or self.rendered != render_sections(self.selected)
        ):
            raise ValueError(
                "Frozen memory selection disagrees with its complete rendered sections or budget."
            )
        if self.memory_status == "unavailable" and (
            self.retrieval_mode != "none" or not self.diagnostic
        ):
            raise ValueError(
                "Unavailable memory requires a diagnostic and no retrieval."
            )
        if self.retrieval_mode == "none" and self.selected:
            raise ValueError("Unscored memory cannot deliver sections.")
        # Meaning-based deduplication happens when the plan is created. The
        # frozen identities and dispositions remain valid across parser revisions.
        ranked = [item.section_id for item in self.ranks]
        classified = [
            *(s.identity for s in self.selected),
            *self.rejected,
            *self.duplicates,
            *self.budget_exclusions,
            *(
                item.section_id
                for item in self.ranks
                if item.rerank_omission is not None or item.rerank_cap_excluded
            ),
        ]
        if self.retrieval_mode == "model":
            if ranked or self.rejected or len(classified) != len(set(classified)):
                raise ValueError(
                    "Model selections require unique dispositions without ranking scores."
                )
            if any(not section.checks_complete for section in self.selected):
                raise ValueError("Model selections require complete lessons.")
            return self
        if len(ranked) != len(set(ranked)) or sorted(ranked) != sorted(classified):
            raise ValueError(
                "Frozen section dispositions disagree with the candidate ranking."
            )
        return self

    def semantic_payload(self) -> dict[str, object]:
        return {
            "node_id": self.node_id,
            "item_index": self.item_index,
            "role": self.role,
            "query": self.query.semantic_payload(),
            "append_after_fragment_count": self.append_after_fragment_count,
            "max_records": self.max_records,
            "max_chars": self.max_chars,
            "policy": self.policy,
            "memory_status": self.memory_status,
            "retrieval_mode": self.retrieval_mode if self.selected else "none",
            "numerical_identity": self.numerical_identity.model_dump()
            if self.selected and self.numerical_identity
            else None,
            "selected": [s.identity for s in self.selected],
            "rendered": self.rendered,
        }

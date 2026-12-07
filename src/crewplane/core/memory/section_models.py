"""Typed Markdown sections and the bounded in-memory retrieval corpus."""

from dataclasses import dataclass
from functools import cached_property
from typing import Literal, Self

from pydantic import (
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from .generated_evidence import verified_evidence_markdown
from .markdown import MAX_EXPANDED_SECTION_BYTES, check_expansion
from .markdown_meaning import markdown_meaning
from .models import Digest, FrozenModel, digest_payload
from .project import MEMORY_FILE, canonical_markdown


class MarkdownSection(FrozenModel):
    path: str
    line: int = Field(ge=1)
    headings: tuple[str, ...]
    scope: str
    markdown: str
    source_hash: Digest
    references: str = ""
    delivery: str | None = None
    checks_complete: bool = True

    @model_serializer(mode="wrap")
    def serialize_section(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, object]:
        return self.omit_empty_fields(handler(self))

    def omit_empty_fields(self, payload: dict[str, object]) -> dict[str, object]:
        if not self.references:
            payload.pop("references", None)
        if self.delivery is None:
            payload.pop("delivery", None)
        if self.checks_complete:
            payload.pop("checks_complete", None)
        return payload

    @property
    def content(self) -> str:
        return "\n\n".join(
            part for part in (self.scope, self.markdown, self.references) if part
        )

    @property
    def encoder_text(self) -> str:
        return "\n".join((" / ".join(self.headings), self.content)).strip()

    @property
    def identity(self) -> str:
        return digest_payload((self.path, self.line, self.headings, self.content))

    @property
    def meaning(self) -> str:
        markdown = self.content.replace("\r\n", "\n").replace("\r", "\n")
        return markdown_meaning(self.path, verified_evidence_markdown(markdown))

    @model_validator(mode="after")
    def validate_location(self) -> Self:
        if not canonical_markdown(self.path) or not self.markdown.strip():
            raise ValueError("Invalid Markdown section.")
        return self


@dataclass
class SectionBudget:
    """Bound expanded text and per-section overhead across the entire corpus."""

    remaining: int = MAX_EXPANDED_SECTION_BYTES

    def charge(self, size: int) -> None:
        check_expansion(size, self.remaining)
        self.remaining -= size

    def charge_section(self, section: MarkdownSection) -> None:
        self.charge(
            256
            + len(section.path.encode())
            + len(section.markdown.encode())
            + len(section.scope.encode())
            + len(section.references.encode())
            + len((section.delivery or "").encode())
            + sum(len(title.encode()) for title in section.headings)
        )


@dataclass(frozen=True)
class PreparedMemory:
    snapshot_id: str
    sections: tuple[MarkdownSection, ...]
    engine: Literal["memory", "fts5"] = "memory"
    diagnostic: str = ""
    status: Literal["available", "unavailable"] = "available"
    root_path: str = MEMORY_FILE

    @cached_property
    def by_id(self) -> dict[str, MarkdownSection]:
        return {section.identity: section for section in self.sections}


def section_contents(
    sections: tuple[MarkdownSection, ...],
) -> list[tuple[int, tuple[str, ...], str, str, str, bool]]:
    """Compare existing lesson contents across a staged modification."""
    return [
        (
            section.line,
            section.headings,
            section.scope,
            section.markdown,
            section.references,
            section.checks_complete,
        )
        for section in sections
    ]

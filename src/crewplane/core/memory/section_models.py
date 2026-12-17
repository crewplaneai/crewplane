"""Typed Markdown sections and the bounded in-memory retrieval corpus."""

from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cached_property
from typing import Literal, Self

from pydantic import (
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from .generated_evidence import verified_evidence_markdown
from .lesson_matcher import LessonMatcher
from .markdown import (
    MAX_EXPANDED_SECTION_BYTES,
    check_expansion,
    markdown_lines,
    parse_markdown,
    reference_definitions,
    reference_labels,
)
from .markdown_meaning import comparable_list_item, markdown_meaning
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
    context_digest: Digest | None = None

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
        if self.context_digest is None:
            payload.pop("context_digest", None)
        if self.checks_complete:
            payload.pop("checks_complete", None)
        return payload

    @property
    def end_line(self) -> int:
        """Inclusive authored end line, excluding separately bound references."""
        return self.line + len(markdown_lines(self.markdown)) - 1

    @property
    def content(self) -> str:
        return "\n\n".join(
            part for part in (self.scope, self.markdown, self.references) if part
        )

    @cached_property
    def search_text(self) -> str:
        """Keep authored terms and only the link definitions this bullet uses."""
        if self.delivery is None or "]:" not in self.markdown:
            return self.content

        # Delivery can include generated HTML and source directories from rebased links.
        env: dict[str, object] = {}
        if self.references:
            parse_markdown(self.references, env, blocks_only=True)
        external = set(reference_definitions(env))
        blocks = parse_markdown(self.markdown, env, inline_definitions=True)
        definitions = reference_definitions(env)
        used = {
            definitions[label]["map"][0]
            for block in blocks
            for label in reference_labels(block)
            if label not in external
        }
        lines = markdown_lines(self.markdown)
        for block in blocks:
            if block.type == "definition" and block.map and block.map[0] not in used:
                start, end = block.map
                lines[start:end] = [""] * (end - start)
        return "\n\n".join(filter(None, (self.scope, "".join(lines), self.references)))

    @property
    def encoder_text(self) -> str:
        return "\n".join((" / ".join(self.headings), self.search_text)).strip()

    @property
    def identity(self) -> str:
        return digest_payload((self.path, self.line, self.headings, self.content))

    @property
    def meaning(self) -> str:
        """Strict move integrity check. LessonMatcher handles advice equivalence."""
        markdown = self.content.replace("\r\n", "\n").replace("\r", "\n")
        return markdown_meaning(
            self.path, verified_evidence_markdown(comparable_list_item(markdown))
        )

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
    matcher_for: Callable[[tuple[MarkdownSection, ...]], LessonMatcher] = field(
        default=LessonMatcher, repr=False, compare=False
    )

    @cached_property
    def lesson_matcher(self) -> LessonMatcher:
        return self.matcher_for(self.sections)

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

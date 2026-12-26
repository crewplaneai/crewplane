"""Pure accepted-source inventory with exact, independently bound windows."""

from __future__ import annotations

import hashlib
from typing import Literal, Self

from pydantic import Field, model_validator

from crewplane.core.memory.policy import within_compilation_deadline

from .models import Digest, FrozenModel, MemoryRevision, MemorySnapshot, digest_payload

SourceKind = Literal["title", "tags", "body", "qualifications", "evidence"]
WINDOW_CHARS = 1200
WINDOW_OVERLAP = 200


def text_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class SourceUnit(FrozenModel):
    record_id: str
    revision_id: str
    kind: SourceKind
    field_id: str
    text: str
    digest: Digest

    @model_validator(mode="after")
    def validate_digest(self) -> Self:
        if self.digest != text_digest(self.text):
            raise ValueError("Source digest disagrees with original text.")
        return self

    @property
    def source_id(self) -> str:
        return digest_payload(
            (self.record_id, self.revision_id, self.kind, self.field_id, self.digest)
        )


class SourceWindow(FrozenModel):
    source_id: Digest
    record_id: str
    revision_id: str
    kind: SourceKind
    field_id: str
    source_digest: Digest
    start: int = Field(strict=True, ge=0)
    end: int = Field(strict=True, gt=0)
    text: str

    @model_validator(mode="after")
    def validate_range(self) -> Self:
        if self.end <= self.start or self.end - self.start != len(self.text):
            raise ValueError("Window text disagrees with its source range.")
        return self

    @property
    def window_id(self) -> str:
        return digest_payload((self.source_id, self.start, self.end))


class SourceInventory(FrozenModel):
    revisions: tuple[tuple[str, MemoryRevision], ...] = ()
    sources: tuple[SourceUnit, ...] = ()
    windows: tuple[SourceWindow, ...] = ()

    @model_validator(mode="after")
    def validate_inventory(self) -> Self:
        owners = {
            (record_id, revision.revision_id) for record_id, revision in self.revisions
        }
        if len({record_id for record_id, _ in self.revisions}) != len(
            self.revisions
        ) or any(revision.disposition != "accepted" for _, revision in self.revisions):
            raise ValueError("Inventory requires unique accepted owners.")
        expected_sources = tuple(
            source
            for record_id, revision in self.revisions
            for source in revision_sources(record_id, revision)
        )
        if self.sources != expected_sources:
            raise ValueError("Sources disagree with complete accepted content.")
        sources = {source.source_id: source for source in self.sources}
        if len(sources) != len(self.sources):
            raise ValueError("Inventory source identities must be unique.")
        if any(
            (source.record_id, source.revision_id) not in owners
            for source in self.sources
        ):
            raise ValueError("Source owner is absent from accepted inventory.")
        if len({window.window_id for window in self.windows}) != len(self.windows):
            raise ValueError("Inventory window identities must be unique.")
        for window in self.windows:
            source = sources.get(window.source_id)
            if source is None or not _matches_source(window, source):
                raise ValueError("Window disagrees with its retained source.")
        return self


def _matches_source(window: SourceWindow, source: SourceUnit) -> bool:
    return (
        (
            window.record_id,
            window.revision_id,
            window.kind,
            window.field_id,
            window.source_digest,
        )
        == (
            source.record_id,
            source.revision_id,
            source.kind,
            source.field_id,
            source.digest,
        )
        and window.end <= len(source.text)
        and window.text == source.text[window.start : window.end]
    )


def build_inventory(
    snapshot: MemorySnapshot, deadline: float | None = None
) -> SourceInventory:
    revisions = tuple(
        (record.record_id, revision)
        for record in within_compilation_deadline(snapshot.records, deadline)
        for revision in record.revisions
        if revision.revision_id == record.accepted_revision
    )
    sources = tuple(
        source
        for record_id, revision in within_compilation_deadline(revisions, deadline)
        for source in revision_sources(record_id, revision)
    )
    return SourceInventory(
        revisions=revisions,
        sources=sources,
        windows=tuple(
            window
            for source in within_compilation_deadline(sources, deadline)
            for window in windows_for_source(source)
        ),
    )


def revision_sources(
    record_id: str, revision: MemoryRevision
) -> tuple[SourceUnit, ...]:
    fields: list[tuple[SourceKind, str, str]] = [
        ("title", "0", revision.title),
        *(("tags", str(index), text) for index, text in enumerate(revision.tags)),
        ("body", "0", revision.body),
        *(
            ("qualifications", str(index), text)
            for index, text in enumerate(revision.qualifications)
        ),
        *(
            ("evidence", evidence.evidence_id, evidence.excerpt)
            for evidence in revision.evidence
        ),
    ]
    return tuple(
        SourceUnit(
            record_id=record_id,
            revision_id=revision.revision_id,
            kind=kind,
            field_id=field_id,
            text=text,
            digest=text_digest(text),
        )
        for kind, field_id, text in fields
        if text
    )


def windows_for_source(source: SourceUnit) -> tuple[SourceWindow, ...]:
    windows = []
    start = 0
    while start < len(source.text):
        end = min(start + WINDOW_CHARS, len(source.text))
        windows.append(
            SourceWindow(
                source_id=source.source_id,
                record_id=source.record_id,
                revision_id=source.revision_id,
                kind=source.kind,
                field_id=source.field_id,
                source_digest=source.digest,
                start=start,
                end=end,
                text=source.text[start:end],
            )
        )
        if end == len(source.text):
            break
        start += WINDOW_CHARS - WINDOW_OVERLAP
    return tuple(windows)


def merge_ranges(ranges: tuple[tuple[int, int], ...]) -> tuple[tuple[int, int], ...]:
    """Merge only touching/overlapping half-open ranges of one retained source."""
    merged: list[tuple[int, int]] = []
    for start, end in sorted(ranges):
        if start < 0 or end <= start:
            raise ValueError("Invalid evidence source range.")
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return tuple(merged)

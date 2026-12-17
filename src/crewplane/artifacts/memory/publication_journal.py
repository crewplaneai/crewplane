"""Durable fingerprints for guarded Markdown publications."""

from pathlib import Path
from typing import Literal, Self

from pydantic import Field, model_validator

from crewplane.architecture.safe_file_reads import read_contained_bytes
from crewplane.artifacts.atomic import atomic_write_bytes, json_bytes
from crewplane.core.memory.learning import LearningIdentity
from crewplane.core.memory.models import Digest, FrozenModel

from .reports import JOURNAL, REPORT_LIMIT


class Operation(FrozenModel):
    path: str
    before: Digest | None
    after: Digest
    proposals: tuple[str, ...]
    stage: Literal["append", "update", "copy", "links", "remove"]
    observed: bool = False
    copied_lessons: dict[Digest, Digest] = Field(default_factory=dict)
    removed_lessons: dict[Digest, Digest] = Field(default_factory=dict)
    repaired_lessons: dict[Digest, Digest] = Field(default_factory=dict)
    section_digests: dict[Digest, Digest] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_lesson_fingerprints(self) -> Self:
        # A copy can carry lessons saved by earlier runs along with this run's proposals.
        if self.copied_lessons and self.stage != "copy":
            raise ValueError("Copied lesson fingerprints require a copy operation.")
        if self.removed_lessons and self.stage != "remove":
            raise ValueError("Removed lessons require a remove operation.")
        if not self.section_digests.keys() <= set(self.proposals):
            raise ValueError("Section fingerprints must identify published proposals.")
        return self


class WriteJournal(FrozenModel):
    identity: LearningIdentity
    baseline_id: Digest
    checkout: tuple[str, ...]
    directory: tuple[int, int]
    operations: tuple[Operation, ...] = Field(min_length=1)
    incomplete_proposals: tuple[Digest, ...] = ()
    capacity_proposals: tuple[Digest, ...] = ()


def write_journal(result_dir: Path, journal: WriteJournal) -> None:
    payload = json_bytes(journal.model_dump(mode="json"))
    if len(payload) > REPORT_LIMIT:
        raise ValueError("Memory write journal exceeds its read limit.")
    atomic_write_bytes(result_dir / JOURNAL, payload, ensure_parent=False)


def read_journal(result_dir: Path) -> WriteJournal:
    return WriteJournal.model_validate_json(
        read_contained_bytes(result_dir, JOURNAL, REPORT_LIMIT)
    )

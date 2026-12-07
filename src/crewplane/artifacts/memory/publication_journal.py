"""Durable fingerprints for guarded Markdown publications."""

from pathlib import Path
from typing import Literal, Self

from pydantic import Field, model_validator

from crewplane.architecture.safe_file_reads import read_contained_bytes
from crewplane.artifacts.atomic import atomic_write_json
from crewplane.core.memory.learning import LearningIdentity
from crewplane.core.memory.models import Digest, FrozenModel

from .reports import JOURNAL, REPORT_LIMIT


class Operation(FrozenModel):
    path: str
    before: Digest | None
    after: Digest
    proposals: tuple[str, ...]
    stage: Literal["append", "copy", "links", "remove"]
    observed: bool = False
    copied_lessons: dict[Digest, Digest] = Field(default_factory=dict)
    repaired_lessons: dict[Digest, Digest] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_copied_lessons(self) -> Self:
        if self.copied_lessons and (
            self.stage != "copy"
            or not self.copied_lessons.keys() <= set(self.proposals)
        ):
            raise ValueError("Copied lessons must belong to the recorded copy.")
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
    atomic_write_json(
        result_dir / JOURNAL, journal.model_dump(mode="json"), ensure_parent=False
    )


def read_journal(result_dir: Path) -> WriteJournal:
    return WriteJournal.model_validate_json(
        read_contained_bytes(result_dir, JOURNAL, REPORT_LIMIT)
    )

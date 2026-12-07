"""Query-blind source conversion and real production-store capacity accounting.

Dataset readers must produce History without questions, answers or evidence
labels. This module deliberately accepts no evaluator or retrieval query input.
Synthetic acceptance represents raw-history retrieval experiments, not learned
memory or the extraction/review lifecycle.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass

from crewplane.artifacts.atomic import json_bytes
from crewplane.core.memory.models import digest_payload
from tests.experiments.memory.record_reference.bounds import (
    RECORD_LIMIT_BYTES,
    enforce_bounds,
)
from tests.experiments.memory.record_reference.models import (
    Acceptance,
    MemoryRecord,
    MemoryRevision,
    MemorySnapshot,
    ProposalProvenance,
)

CONVERSION_REVISION = 1
_SYNTHETIC_DATE = "1970-01-01T00:00:00Z"


@dataclass(frozen=True)
class Turn:
    speaker: str
    text: str
    source_date: str | None = None


@dataclass(frozen=True)
class History:
    history_id: str
    turns: tuple[Turn, ...]

    def __post_init__(self) -> None:
        if not self.history_id or any(not turn.speaker for turn in self.turns):
            raise ValueError("History and speaker identities must be nonempty.")


@dataclass(frozen=True)
class SourceSlice:
    record_id: str
    turn_index: int
    start: int
    end: int
    body_start: int
    source_sha256: str


@dataclass(frozen=True)
class Capacity:
    history_id: str
    source_digest: str
    store_digest: str
    record_bytes: tuple[int, ...]
    store_bytes: int
    blocking_overflow: str | None


@dataclass(frozen=True)
class ConvertedHistory:
    snapshot: MemorySnapshot
    source_slices: tuple[SourceSlice, ...]
    capacity: Capacity

    def require_production_snapshot(self) -> MemorySnapshot:
        """Never allow an oversized experimental corpus to masquerade as a store."""
        if self.capacity.blocking_overflow is not None:
            raise ValueError(self.capacity.blocking_overflow)
        enforce_bounds(self.snapshot)
        return self.snapshot


def read_history(payload: Mapping[str, object]) -> History:
    """Read a canonical export, explicitly excluding all evaluation fields.

    This is not an upstream dataset reader. Upstream adapters require a verified
    pinned schema before they can produce the canonical history/turn format.
    """
    identity = payload.get("history_id")
    raw_turns = payload.get("turns")
    if not isinstance(identity, str) or not isinstance(raw_turns, list):
        raise ValueError("Canonical history requires history_id and a turns list.")
    turns = []
    for item in raw_turns:
        if not isinstance(item, dict):
            raise ValueError("Canonical turn must be an object.")
        speaker, text, date = (
            item.get("speaker"),
            item.get("text"),
            item.get("source_date"),
        )
        if not isinstance(speaker, str) or not isinstance(text, str):
            raise ValueError("Canonical turn speaker and text must be a string.")
        if date is not None and not isinstance(date, str):
            raise ValueError("Canonical source_date must be a string or null.")
        turns.append(Turn(speaker, text, date))
    return History(identity, tuple(turns))


def convert_history(history: History) -> ConvertedHistory:
    records: list[MemoryRecord] = []
    ranges: list[SourceSlice] = []
    for index, turn in enumerate(history.turns):
        start = 0
        while True:
            record, end, prefix_length = _next_record(history, index, start)
            records.append(record)
            ranges.append(
                SourceSlice(
                    record.record_id,
                    index,
                    start,
                    end,
                    prefix_length,
                    hashlib.sha256(turn.text.encode("utf-8")).hexdigest(),
                )
            )
            if end == len(turn.text):
                break
            start = end
    snapshot = MemorySnapshot(
        transaction_id="raw-history-conversion", records=tuple(records)
    )
    return ConvertedHistory(
        snapshot, tuple(ranges), measure_capacity(history, snapshot)
    )


def _next_record(
    history: History, index: int, start: int
) -> tuple[MemoryRecord, int, int]:
    turn = history.turns[index]
    prefix = f"Speaker: {turn.speaker}\n"
    if turn.source_date is not None:
        prefix += f"Source date: {turn.source_date}\n"
    prefix += "\n"
    # JSON escaping and repeated digest/identity overhead, not token estimates,
    # determine the maximum source prefix which fits one production record.
    low, high = start, len(turn.text)
    empty = _record(history, index, start, start, prefix)
    if len(json_bytes(empty.model_dump(mode="json"))) > RECORD_LIMIT_BYTES:
        raise ValueError("Source metadata cannot fit a production memory record.")
    while low < high:
        middle = (low + high + 1) // 2
        candidate = _record(history, index, start, middle, prefix)
        if len(json_bytes(candidate.model_dump(mode="json"))) <= RECORD_LIMIT_BYTES:
            low = middle
        else:
            high = middle - 1
    if low == start and start < len(turn.text):
        raise ValueError("A source character cannot fit a production memory record.")
    return _record(history, index, start, low, prefix), low, len(prefix)


def _record(
    history: History, index: int, start: int, end: int, prefix: str
) -> MemoryRecord:
    source_identity = digest_payload((history.history_id, index, start, end))
    revision_id = f"r-{source_identity}"
    provenance = ProposalProvenance(
        author="human", source_identity=f"raw-history:{source_identity}"
    )
    content = {
        "title": "Historical dialogue",
        "body": prefix + history.turns[index].text[start:end],
        "tags": [],
        "qualifications": [
            "Raw-history experiment; synthetic acceptance, not extracted guidance."
        ],
    }
    content_digest = digest_payload(content)
    evidence_digest = digest_payload([])
    candidate_digest = digest_payload(
        {
            "content_digest": content_digest,
            "evidence_digest": evidence_digest,
            "provenance": provenance.model_dump(mode="json"),
            "expected_accepted_revision": None,
        }
    )
    revision = MemoryRevision(
        revision_id=revision_id,
        title=str(content["title"]),
        body=str(content["body"]),
        qualifications=(
            "Raw-history experiment; synthetic acceptance, not extracted guidance.",
        ),
        provenance=provenance,
        proposal_identity=digest_payload(
            (CONVERSION_REVISION, source_identity, content_digest)
        ),
        content_digest=content_digest,
        evidence_digest=evidence_digest,
        candidate_digest=candidate_digest,
        disposition="accepted",
        created_at=_SYNTHETIC_DATE,
        acceptance=Acceptance(
            accepted_at=_SYNTHETIC_DATE, candidate_digest=candidate_digest
        ),
    )
    return MemoryRecord(
        record_id=f"m-{source_identity}",
        revisions=(revision,),
        accepted_revision=revision_id,
    )


def measure_capacity(history: History, snapshot: MemorySnapshot) -> Capacity:
    payload = json_bytes(snapshot.model_dump(mode="json"))
    record_sizes = tuple(
        len(json_bytes(record.model_dump(mode="json"))) for record in snapshot.records
    )
    overflow = None
    try:
        enforce_bounds(snapshot)
    except ValueError as exc:
        overflow = str(exc)
    return Capacity(
        history.history_id,
        digest_payload(
            [(turn.speaker, turn.text, turn.source_date) for turn in history.turns]
        ),
        hashlib.sha256(payload).hexdigest(),
        record_sizes,
        len(payload),
        overflow,
    )


def recover_turn_texts(converted: ConvertedHistory) -> tuple[str, ...]:
    """Reconstruct exact source text as a fidelity diagnostic, not retrieval input."""
    records = {record.record_id: record for record in converted.snapshot.records}
    turns: dict[int, str] = {}
    for source in converted.source_slices:
        record = records[source.record_id]
        text = record.revisions[0].body[source.body_start :]
        if (
            len(text) != source.end - source.start
            or len(turns.get(source.turn_index, "")) != source.start
        ):
            raise ValueError("Conversion source ranges are inconsistent.")
        turns[source.turn_index] = turns.get(source.turn_index, "") + text
    for source in converted.source_slices:
        if (
            hashlib.sha256(turns[source.turn_index].encode("utf-8")).hexdigest()
            != source.source_sha256
        ):
            raise ValueError("Conversion source digest mismatch.")
    return tuple(turns.values())

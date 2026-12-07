from crewplane.artifacts.atomic import json_bytes
from crewplane.core.memory.policy import within_compilation_deadline

from .models import MemorySnapshot

STORE_LIMIT_BYTES = 16 * 1024 * 1024
RECORD_LIMIT_BYTES = 32 * 1024


def enforce_bounds(snapshot: MemorySnapshot, deadline: float | None = None) -> None:
    """Reject oversized records or stores with ValueError, without trimming history.

    Limits count the serialized JSON bytes, including all retained revisions.
    Record limits are checked in record order before the aggregate store limit.
    """
    for record in within_compilation_deadline(snapshot.records, deadline):
        if len(json_bytes(record.model_dump(mode="json"))) > RECORD_LIMIT_BYTES:
            raise ValueError(
                f"Memory record {record.record_id} exceeds the {RECORD_LIMIT_BYTES}-byte limit including retained revisions; no history was trimmed."
            )
    if len(json_bytes(snapshot.model_dump(mode="json"))) > STORE_LIMIT_BYTES:
        raise ValueError(
            f"Memory store exceeds the {STORE_LIMIT_BYTES}-byte limit; no history was trimmed."
        )

"""Fixed candidate policy for project memory retrieval."""

import time
from collections.abc import Iterable, Iterator

SCORING_TIMEOUT_SECONDS = 300.0
SCORING_MEMORY_BYTES = 8 * 1024**3
SCORING_BATCH_SIZE = 8

MAX_QUERY_CHARS = 32_000
RECALL_CANDIDATE_CHARS = 32_000
RECALL_REQUEST_CHARS = 128_000
MAX_QUERY_TERMS = 256
MAX_FACETS = 4
CLASS_CHAR_LIMITS = (12_000, 12_000, 8_000)
CLASS_TERM_LIMITS = (96, 96, 64)
WINDOW_CHARS = 1_200
WINDOW_OVERLAP = 200
LEXICAL_LIMIT = 64
DENSE_LIMIT = 64
IDENTIFIER_LIMIT = 16
RESERVED_PER_LIST = 8
POOL_LIMIT = 128
PAIR_LIMIT = MAX_FACETS * POOL_LIMIT
RRF_CONSTANT = 60
ENCODER_TOKEN_LIMIT = 8_192
RERANKER_TOKEN_LIMIT = 8_192


def remaining_compilation_time(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Whole memory compilation deadline exceeded.")
    return remaining


def within_compilation_deadline[T](
    items: Iterable[T], deadline: float | None
) -> Iterator[T]:
    if deadline is None:
        yield from items
        return
    remaining_compilation_time(deadline)
    for item in items:
        remaining_compilation_time(deadline)
        yield item
    remaining_compilation_time(deadline)

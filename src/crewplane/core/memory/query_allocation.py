"""Deterministic capacity allocation independent of semantic output ordering."""

from collections import deque
from collections.abc import Iterator

from .policy import CLASS_CHAR_LIMITS, CLASS_TERM_LIMITS, MAX_QUERY_TERMS


def share_capacity(lengths: list[int], capacity: int) -> list[int]:
    if sum(lengths) <= capacity:
        return lengths.copy()
    low, high = 0, capacity + 1
    while low + 1 < high:
        middle = (low + high) // 2
        if sum(min(length, middle) for length in lengths) <= capacity:
            low = middle
        else:
            high = middle
    limits = [min(length, low) for length in lengths]
    remaining = capacity - sum(limits)
    for index, length in enumerate(lengths):
        if remaining and limits[index] < length:
            limits[index] += 1
            remaining -= 1
    return limits


def character_limits(lengths: list[int], classes: list[int]) -> list[int]:
    totals = [
        sum(n for n, c in zip(lengths, classes, strict=True) if c == group)
        for group in range(3)
    ]
    allowances = [
        min(total, limit)
        for total, limit in zip(totals, CLASS_CHAR_LIMITS, strict=True)
    ]
    extra = share_capacity(
        [
            total - allowance
            for total, allowance in zip(totals, allowances, strict=True)
        ],
        sum(CLASS_CHAR_LIMITS) - sum(allowances),
    )
    result = [0] * len(lengths)
    for group, (allowance, addition) in enumerate(zip(allowances, extra, strict=True)):
        indices = [index for index, value in enumerate(classes) if value == group]
        shares = share_capacity(
            [lengths[index] for index in indices], allowance + addition
        )
        for index, share in zip(indices, shares, strict=True):
            result[index] = share
    return result


def admitted_terms(found: list[tuple[str, ...]], classes: list[int]) -> set[str]:
    queues = [
        deque(
            iter(terms)
            for terms, group in zip(found, classes, strict=True)
            if group == kind
        )
        for kind in range(3)
    ]
    admitted: set[str] = set()
    for queue, budget in zip(queues, CLASS_TERM_LIMITS, strict=True):
        while budget and _admit_next(queue, admitted):
            budget -= 1
    while len(admitted) < MAX_QUERY_TERMS:
        changed = False
        for queue in queues:
            if len(admitted) < MAX_QUERY_TERMS:
                changed = _admit_next(queue, admitted) or changed
        if not changed:
            break
    return admitted


def _admit_next(queue: deque[Iterator[str]], admitted: set[str]) -> bool:
    while queue:
        candidates = queue.popleft()
        for term in candidates:
            if term not in admitted:
                admitted.add(term)
                queue.append(candidates)
                return True
    return False

"""Cancellation-safe filesystem work for project memory."""

import asyncio
import time
from collections.abc import Callable
from contextvars import copy_context
from functools import partial
from threading import Event


def remaining_setup_time(deadline: float | None) -> float:
    """Return the remaining setup budget, or infinity for an unbounded operation."""
    if deadline is None:
        return float("inf")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Memory init deadline expired.")
    return remaining


async def copy_memory_assets(operation: Callable[[Event], None]) -> None:
    """On cancellation, signal the worker and wait for it to release its files."""
    stop = Event()
    await complete_memory_io(partial(operation, stop), stop)


async def complete_memory_io[T](
    operation: Callable[[], T], stop: Event | None = None
) -> T:
    """Finish owned I/O before releasing its files and retain failures under cancellation."""
    worker = asyncio.get_running_loop().run_in_executor(
        None, copy_context().run, operation
    )
    cancelled: asyncio.CancelledError | None = None
    while not worker.done():
        try:
            await asyncio.wait((worker,))
        except asyncio.CancelledError as exc:
            cancelled = exc
            if stop is not None:
                stop.set()
    try:
        result = worker.result()
    except Exception as exc:
        if cancelled is not None:
            raise cancelled from exc
        raise
    if cancelled is not None:
        raise cancelled
    return result

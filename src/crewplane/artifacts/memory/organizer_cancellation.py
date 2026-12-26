"""Retire permission losses observed before a cancelled filing took the lock."""

import asyncio
from collections.abc import Callable
from functools import partial

from .io import complete_memory_io
from .permission_session import PermissionSession, RetirementFailed
from .permissions import PermissionObservation
from .publication_io import writer_lock


def _retire(
    observation: PermissionObservation, learning_enabled: Callable[[], bool] | None
) -> tuple[Exception, ...]:
    session = PermissionSession.open(observation.snapshot, learning_enabled)
    failures: list[Exception] = []
    try:
        with session.publishing(observation.lost_issuance_ids):
            pass
    except RetirementFailed:
        # Initial retirement already raised the failure recorded on the session.
        raise
    except (OSError, ValueError) as error:
        failures.append(error)
    if session.retirement_failed:
        failures.append(RetirementFailed("Could not retire missing revisions."))
    return tuple(failures)


async def _retire_under_lock(
    observation: PermissionObservation, learning_enabled: Callable[[], bool] | None
) -> tuple[Exception, ...]:
    failures: tuple[Exception, ...] = ()
    try:
        async with writer_lock(observation.snapshot):
            try:
                failures = await complete_memory_io(
                    partial(_retire, observation, learning_enabled)
                )
            except (OSError, ValueError) as error:
                failures = (error,)
    except (OSError, ValueError) as error:
        return (*failures, error)
    return failures


async def retire_cancelled_losses(
    observation: PermissionObservation | None,
    learning_enabled: Callable[[], bool] | None,
) -> tuple[Exception, ...]:
    """Drain cleanup through repeated cancellation and return failures in order."""
    if observation is None or not observation.lost_issuance_ids:
        return ()

    cleanup = asyncio.create_task(_retire_under_lock(observation, learning_enabled))
    while not cleanup.done():
        try:
            await asyncio.wait((cleanup,))
        except asyncio.CancelledError:
            continue
    return cleanup.result()

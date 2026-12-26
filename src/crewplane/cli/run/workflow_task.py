"""Own workflow task settlement and retain process cleanup evidence."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Coroutine

from crewplane.runtime.agent.process.drain import (
    ProcessDrainError,
    unconfirmed_process_cleanup,
)
from crewplane.runtime.exception_chain import find_exception


class WorkflowTask[Result]:
    """Keep the workflow's implicit cleanup chain across task retrieval."""

    def __init__(self, workflow_call: Coroutine[object, object, Result]) -> None:
        self._caller_error = sys.exception()
        self._cleanup_context: BaseException | None = None
        self._started = False
        self._workflow_call = workflow_call
        self.task = asyncio.create_task(self._run())

    async def _run(self) -> Result:
        self._started = True
        try:
            return await self._workflow_call
        except BaseException as exc:
            # Both result() and exception() raise for a cancelled task, which can
            # replace its context with the exception being handled by the owner.
            if unconfirmed_process_cleanup(exc.__context__) is not None:
                self._cleanup_context = exc.__context__
            raise

    async def result(self) -> Result:
        try:
            return await self.task
        except BaseException as exc:
            if not self._started:
                self._workflow_call.close()
            if self._cleanup_context is not None:
                exc.__context__ = self._cleanup_context
            raise

    async def cancel_for_owner(self, cancellation: asyncio.CancelledError) -> None:
        """Drain even a completed task before propagating owner cancellation."""
        if not self.task.done():
            self.task.cancel()
        try:
            await self.result()
        except BaseException as exc:
            cleanup_error = find_exception(exc, ProcessDrainError, self._caller_error)
            if cleanup_error is not None:
                cancellation.__cause__ = cleanup_error
            elif exc is not cancellation and cancellation.__cause__ is None:
                cancellation.__cause__ = exc

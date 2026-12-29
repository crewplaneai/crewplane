"""Presentation and independent delivery of one complete learning payload."""

import os
import stat
import sys
from io import TextIOWrapper
from pathlib import Path
from typing import IO, TypeGuard

from rich.console import Console

from crewplane.architecture.contracts.run_summary import LEARNING_END, LEARNING_START
from crewplane.artifacts.memory.reports import merge_summary, save_outcome
from crewplane.core.memory.learning import LEARNING_REPORT_VERSION, LearningOutcome
from crewplane.observability.log_presentation.limits import (
    DEFAULT_MAX_DISPLAY_CHARS_PER_RECORD,
)
from crewplane.observability.log_presentation.sanitize import sanitize_text

from .learning_rendering import render_body
from .rendering import terminal_text

REPORT_FORMAT_MARKER = f"<!-- report format {LEARNING_REPORT_VERSION} -->\n"
_RECEIPT_METADATA_FAILURE = "receipt delivery metadata"


def render_learning(outcome: LearningOutcome, for_summary: bool = False) -> str:
    body = render_body(outcome, for_summary)
    if not for_summary:
        return "## Project memory\n\n" + body
    return (
        LEARNING_START
        + f"<!-- attempt {outcome.identity.attempt_id} {outcome.report_status} -->\n"
        + (
            f"<!-- preparation revision {outcome.preparation_revision} -->\n"
            if outcome.preparation_revision
            else ""
        )
        + (
            f"<!-- delivery revision {outcome.delivery_revision} -->\n"
            if outcome.delivery_revision
            else ""
        )
        + REPORT_FORMAT_MARKER
        + body
        + LEARNING_END
    )


def emit_provider_diagnostic(console: Console, diagnostic: str | None) -> None:
    """Show untrusted provider text only on the attached terminal."""
    if (
        not diagnostic
        or console.quiet
        or console.file.closed
        or not console.file.isatty()
    ):
        return
    text = sanitize_text(diagnostic).strip()
    limit = DEFAULT_MAX_DISPLAY_CHARS_PER_RECORD
    if len(text) > limit:
        # Progress can fill the start of the capture before the actual error.
        tail = text[-limit:]
        text = tail.partition("\n")[2] or tail
    if text:
        emit(console, "Provider output: " + " ".join(text.splitlines()))


def emit(console: Console, text: str) -> bool:
    try:
        stream = console.file
        payload = terminal_text(text) + "\n"
        if _is_process_pipe(stream):
            _write_process_pipe(stream, payload)
        else:
            stream.write(payload)
            stream.flush()
        return True
    except (OSError, ValueError):
        return False


def _is_process_pipe(stream: IO[str]) -> TypeGuard[TextIOWrapper]:
    if not isinstance(stream, TextIOWrapper) or (
        stream is not sys.__stdout__ and stream is not sys.__stderr__
    ):
        return False
    mode = os.fstat(stream.fileno()).st_mode
    return stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode)


def _write_process_pipe(stream: TextIOWrapper, payload: str) -> None:
    # A failed buffered write would be retried at interpreter shutdown.
    stream.flush()
    pending = memoryview(
        payload.encode(stream.encoding or "utf-8", stream.errors or "strict")
    )
    while pending:
        pending = pending[os.write(stream.fileno(), pending) :]


def persist_receipt(result_dir: Path, outcome: LearningOutcome) -> bool:
    try:
        save_outcome(result_dir, outcome)
        return True
    except (OSError, ValueError):
        return False


def persist_summary(stages: Path, outcome: LearningOutcome) -> bool:
    try:
        merge_summary(
            Path(outcome.summary_path),
            learning=render_learning(outcome, for_summary=True),
            stages=stages,
        )
        return True
    except (OSError, ValueError):
        return False


def prepare_delivery(
    stages: Path, result_dir: Path, outcome: LearningOutcome, _console: Console
) -> LearningOutcome:
    """Prepare receipt and summary independently and return their observed state.

    The receipt and summary can predate observations from later copies.
    """
    del _console
    outcome = outcome.model_copy(
        update={"prepared_copies": (), "summary_delivery": "pending"}
    )
    receipt_copy = outcome.model_copy(
        update={"prepared_copies": ("receipt",), "receipt_delivery": "prepared"}
    )
    receipt = persist_receipt(result_dir, receipt_copy)
    current = (
        receipt_copy
        if receipt
        else outcome.model_copy(
            update={
                "receipt_delivery": "failed",
                "delivery_errors": ("receipt preparation",),
            }
        )
    )
    summary_copy = current.model_copy(
        update={
            "summary_delivery": "prepared",
            "prepared_copies": (*current.prepared_copies, "summary"),
        }
    )
    if persist_summary(stages, summary_copy):
        current = summary_copy
    else:
        current = current.model_copy(
            update={
                "summary_delivery": "failed",
                "delivery_errors": (*current.delivery_errors, "summary preparation"),
            }
        )
    return current


def finalize_delivery(
    stages: Path, result_dir: Path, outcome: LearningOutcome, console: Console
) -> LearningOutcome:
    """Finalize each copy independently and return the latest observed state.

    A surviving receipt or summary can be older than the returned state if
    recording the later delivery observations fails.
    """
    current = outcome.model_copy(
        update={
            "report_status": "finalized",
            "receipt_delivery": "finalized",
            "delivery_revision": 1,
        }
    )
    receipt_written = persist_receipt(result_dir, current)
    if not receipt_written:
        current = current.model_copy(
            update={
                "receipt_delivery": "failed",
                "report_status": "partial",
                "delivery_errors": (*current.delivery_errors, "receipt finalization"),
            }
        )
    current = current.model_copy(
        update={"summary_delivery": "finalized", "delivery_revision": 2}
    )
    summary_written = persist_summary(stages, current)
    if not summary_written:
        current = current.model_copy(
            update={
                "summary_delivery": "failed",
                "report_status": "partial" if receipt_written else "failed",
                "delivery_errors": (*current.delivery_errors, "summary finalization"),
            }
        )
    terminal = emit(console, render_learning(current))
    delivered = current.model_copy(
        update={
            "terminal_delivery": "emitted" if terminal else "failed",
            "delivery_errors": current.delivery_errors
            if terminal
            else (*current.delivery_errors, "terminal finalization"),
        }
    )
    if delivered != current:
        delivered = delivered.model_copy(update={"delivery_revision": 3})
    return _reconcile_delivery_metadata(
        stages,
        result_dir,
        current,
        delivered,
        receipt_written,
        summary_written,
        console,
    )


def _reconcile_delivery_metadata(
    stages: Path,
    result_dir: Path,
    before_terminal: LearningOutcome,
    delivered: LearningOutcome,
    receipt_written: bool,
    summary_written: bool,
    console: Console,
) -> LearningOutcome:
    """Record observations without retrying failed initial copy writes."""
    if receipt_written and not persist_receipt(result_dir, delivered):
        delivered = delivered.model_copy(
            update={
                "report_status": "partial",
                "delivery_revision": 3,
                "delivery_errors": (
                    *delivered.delivery_errors,
                    _RECEIPT_METADATA_FAILURE,
                ),
            }
        )
        if delivered.terminal_delivery != "failed":
            emit(
                console,
                f"Learning receipt delivery metadata could not be updated at {delivered.receipt_path}.",
            )
    if (
        summary_written
        and before_terminal != delivered
        and not persist_summary(stages, delivered)
    ):
        delivered = delivered.model_copy(
            update={
                "report_status": "partial",
                "delivery_revision": 4,
                "delivery_errors": (
                    *delivered.delivery_errors,
                    "summary delivery metadata",
                ),
            }
        )
        if receipt_written:
            persist_receipt(result_dir, delivered)
        if delivered.terminal_delivery != "failed":
            emit(
                console,
                f"Learning summary delivery metadata could not be updated at {delivered.summary_path}.",
            )
    return delivered

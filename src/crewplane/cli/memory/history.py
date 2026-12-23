"""Display retained learning history without repairing or publishing anything."""

from __future__ import annotations

import asyncio
import re
from collections import deque
from collections.abc import AsyncIterator
from concurrent.futures import Future
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from threading import Lock
from typing import IO, TYPE_CHECKING

from markdown_it.common.utils import unescapeAll

from crewplane.architecture.contracts.run_summary import (
    LEARNING_END,
    LEARNING_START,
    split_learning_summary,
)
from crewplane.architecture.safe_file_reads import read_contained_bytes
from crewplane.artifacts.memory.io import complete_memory_io
from crewplane.artifacts.memory.reports import (
    RECEIPT,
    REPORT_LIMIT,
    read_attempt,
    read_outcome,
    recorded_summary_path,
    summary_locator,
)
from crewplane.artifacts.memory.selections import read_memory_execution_plan
from crewplane.artifacts.naming import run_summary_relative_path

from .learning_rendering import display_markdown
from .learning_report import emit, render_learning

if TYPE_CHECKING:
    from rich.console import Console

    from crewplane.artifacts.run_history import RunHistoryRecord
    from crewplane.core.memory.learning import LearningOutcome


async def historical_report(
    _project: Path,  # noqa: ARG001 - Callers supply the project, but history uses recorded paths.
    record: RunHistoryRecord,
    console: Console,
) -> None:
    """Show recorded state, including pending state, without acquiring a writer lock."""
    async with _report_turn(console.file):
        await _emit(
            console,
            f"Historical learning report for {record.run_dir.name}. No new learning was run.",
        )
        await _emit(
            console,
            "Recorded locations belong to the original run; current memory files were not checked.",
        )
        await _display_retained_learning(record, console)


# Only queue membership is shared across event loops. No lock is held during I/O.
_report_queues: dict[int, deque[Future[None]]] = {}
_queue_lock = Lock()


@asynccontextmanager
async def _report_turn(stream: IO[str]) -> AsyncIterator[None]:
    stream_id = id(stream)
    turn: Future[None] = Future()
    with _queue_lock:
        queue = _report_queues.setdefault(stream_id, deque())
        waiting = bool(queue)
        queue.append(turn)

    try:
        if waiting:
            await asyncio.shield(asyncio.wrap_future(turn))
        yield
    finally:
        with _queue_lock:
            owner = queue[0] is turn
            queue.remove(turn)
            if not queue:
                del _report_queues[stream_id]
            elif owner:
                queue[0].set_result(None)


async def _emit(console: Console, message: str) -> None:
    await complete_memory_io(partial(emit, console, message))


async def _display_retained_learning(
    record: RunHistoryRecord, console: Console
) -> None:
    outcome = await _read_receipt(record, console)
    summary = await _select_summary(record, outcome, console)
    if summary is None:
        if outcome is None:
            await _emit(console, "No learning report is retained for this run.")
        else:
            await _emit(console, render_learning(outcome))
        return

    path, body = summary
    await _emit(console, f"Original summary: {path}")
    if outcome is None:
        await _emit(console, "Summary is the only surviving learning copy.")
        source = await asyncio.to_thread(_summary_path_from_plan, record, path)
    else:
        source = outcome.summary_path
    await _emit(console, _summary_for_terminal(body, source))


async def _read_receipt(
    record: RunHistoryRecord, console: Console
) -> LearningOutcome | None:
    try:
        outcome = await asyncio.to_thread(read_outcome, record.results_dir)
    except (OSError, ValueError, RecursionError):
        await _emit(console, "The original learning receipt could not be read.")
        return None
    if outcome is not None:
        await asyncio.to_thread(_validate_outcome_identity, record, outcome)
    return outcome


def _validate_outcome_identity(
    record: RunHistoryRecord, outcome: LearningOutcome
) -> None:
    identity = outcome.identity
    try:
        attempt = read_attempt(record.run_dir)
    except FileNotFoundError:
        if not (
            outcome.extraction_status == "failed"
            and outcome.extraction_reason_code == "attempt_unavailable"
            and outcome.baseline_id is None
            and outcome.child_artifact is None
            and outcome.report_status != "prepared"
        ):
            raise
    else:
        if identity != attempt:
            raise ValueError("Learning identity differs from the original attempt.")
    _match_plan(
        record, identity.run_id, identity.artifact_key, identity.workflow_signature
    )


def _resolve_summary_path(
    record: RunHistoryRecord, outcome: LearningOutcome | None
) -> Path | None:
    try:
        path = recorded_summary_path(record.run_dir)
    except (OSError, ValueError, RecursionError):
        if outcome is not None:
            _validate_display_paths(record, outcome, None)
        return None
    if outcome is not None:
        return record.run_dir / _validate_display_paths(record, outcome, path)
    if path is None:
        return record.run_dir / run_summary_relative_path()
    return path


def _read_summary(
    record: RunHistoryRecord, outcome: LearningOutcome | None
) -> tuple[Path, str] | None:
    path = _resolve_summary_path(record, outcome)
    if path is None:
        return None
    try:
        data = read_contained_bytes(
            record.run_dir,
            path.relative_to(record.run_dir).as_posix(),
            REPORT_LIMIT,
        )
        section = split_learning_summary(data.decode())[1]
    except (OSError, ValueError, RecursionError):
        return None
    if not section:
        return None

    header, _, remainder = section.removeprefix(LEARNING_START).partition("\n")
    _validate_summary_attempt(record, outcome, header)
    return path, remainder


def _validate_summary_attempt(
    record: RunHistoryRecord, outcome: LearningOutcome | None, header: str
) -> None:
    if outcome is None:
        identity = read_attempt(record.run_dir)
        _match_plan(
            record, identity.run_id, identity.artifact_key, identity.workflow_signature
        )
    else:
        identity = outcome.identity
    if header not in {
        f"<!-- attempt {identity.attempt_id} {state} -->"
        for state in ("prepared", "finalized", "partial", "failed")
    }:
        raise ValueError("Learning summary does not match the original attempt.")


async def _select_summary(
    record: RunHistoryRecord, outcome: LearningOutcome | None, console: Console
) -> tuple[Path, str] | None:
    summary = await asyncio.to_thread(_read_summary, record, outcome)
    if summary is None:
        return None

    path, remainder = summary
    body = remainder.partition("<!-- report format 2 -->\n")[2].removesuffix(
        LEARNING_END
    )
    if not remainder.endswith(LEARNING_END) or not body.strip():
        if outcome is None:
            raise ValueError("The retained learning summary is incomplete.")
        await _emit(
            console,
            "The retained summary is incomplete; showing the original receipt.",
        )
        return None

    revision = _summary_revision(remainder)
    if (
        outcome is not None
        and (outcome.preparation_revision, outcome.delivery_revision) > revision
    ):
        return None
    return path, body


def _summary_revision(remainder: str) -> tuple[int, int]:
    preparation = re.match(r"<!-- preparation revision 1 -->\n", remainder)
    if preparation:
        remainder = remainder[preparation.end() :]
    delivery = re.match(r"<!-- delivery revision ([0-9]+) -->\n", remainder)
    return int(preparation is not None), int(delivery[1]) if delivery else 0


def _validate_display_paths(
    record: RunHistoryRecord, outcome: LearningOutcome, summary: Path | None
) -> str:
    receipt = (record.results_dir / RECEIPT).absolute()
    state = receipt.parents[2]
    original_receipt = Path(outcome.receipt_path)
    original_state = original_receipt.parent.parent.parent
    original_summary = Path(outcome.summary_path)
    if (
        not original_state.is_absolute()
        or original_state / receipt.relative_to(state) != original_receipt
        or not original_summary.is_absolute()
    ):
        raise ValueError("Learning report paths do not match the original run.")
    original_run = original_state / record.run_dir.absolute().relative_to(state)
    locator = summary_locator(original_run, original_summary)
    if summary is not None and summary_locator(record.run_dir, summary) != locator:
        raise ValueError("Learning report paths do not match the original run.")
    return locator


def _summary_path_from_plan(record: RunHistoryRecord, path: Path) -> str | None:
    try:
        plan = read_memory_execution_plan(record.run_dir)
        _match_plan(record, plan.run_id, plan.run_key_name, plan.workflow_signature)
    except (OSError, ValueError, RecursionError):
        return None
    root = Path(plan.context_root)
    return str(root / path.relative_to(record.run_dir)) if root.is_absolute() else None


def _summary_for_terminal(body: str, source: str | None) -> str:
    headline, separator, details = body.partition("\n\n")
    if headline.startswith("Learning failed. "):
        headline = unescapeAll(headline)
    display = "## Project memory\n\n" + headline
    diagnostic, break_after, remaining = details.partition("\n\n")
    if diagnostic.startswith("Reevaluation failed. "):
        display += separator + unescapeAll(diagnostic)
        separator, details = break_after, remaining
    if source is not None and details:
        details = display_markdown(source, details, "")
    return display + separator + details


def _match_plan(
    record: RunHistoryRecord, run_id: str, key: str, signature: str
) -> None:
    if (run_id, key, signature) != (
        record.manifest.run_id,
        record.manifest.run_key_name,
        record.manifest.workflow_signature,
    ):
        raise ValueError("Learning identity does not match the original run manifest.")

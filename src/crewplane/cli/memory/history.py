"""Display retained learning history without repairing or publishing anything."""

import re
from pathlib import Path

from markdown_it.common.utils import unescapeAll
from rich.console import Console

from crewplane.architecture.contracts.run_summary import (
    LEARNING_END,
    LEARNING_START,
    split_learning_summary,
)
from crewplane.architecture.safe_file_reads import read_contained_bytes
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
from crewplane.artifacts.run_history import RunHistoryRecord
from crewplane.core.memory.learning import LearningOutcome

from .learning_rendering import display_markdown
from .learning_report import emit, render_learning


async def historical_report(
    _project: Path, record: RunHistoryRecord, console: Console
) -> None:
    """Show recorded state, including pending state, without acquiring a writer lock."""
    del _project
    emit(
        console,
        f"Historical learning report for {record.run_dir.name}. No new learning was run.",
    )
    emit(
        console,
        "Recorded locations belong to the original run; current memory files were not checked.",
    )
    outcome = None
    try:
        outcome = read_outcome(record.results_dir)
    except (OSError, ValueError, RecursionError):
        emit(console, "The original learning receipt could not be read.")
    if outcome is not None:
        _validate_outcome_identity(record, outcome)
    try:
        path = recorded_summary_path(record.run_dir)
    except (OSError, ValueError, RecursionError):
        path = None
        if outcome is not None:
            _validate_display_paths(record, outcome, None)
    else:
        if outcome is not None:
            locator = _validate_display_paths(record, outcome, path)
            path = record.run_dir / locator
        elif path is None:
            path = record.run_dir / run_summary_relative_path()
    section = ""
    if path is not None:
        try:
            data = read_contained_bytes(
                record.run_dir,
                path.relative_to(record.run_dir).as_posix(),
                REPORT_LIMIT,
            )
            section = split_learning_summary(data.decode())[1]
        except (OSError, ValueError, RecursionError):
            pass
    if section and path is not None:
        identity = (
            outcome.identity if outcome is not None else read_attempt(record.run_dir)
        )
        _match_plan(
            record, identity.run_id, identity.artifact_key, identity.workflow_signature
        )
        header, _, remainder = section.removeprefix(LEARNING_START).partition("\n")
        if header not in {
            f"<!-- attempt {identity.attempt_id} {state} -->"
            for state in ("prepared", "finalized", "partial", "failed")
        }:
            raise ValueError("Learning summary does not match the original attempt.")
        if not section.endswith(LEARNING_END) or (
            not section.partition("<!-- report format 2 -->\n")[2]
            .removesuffix(LEARNING_END)
            .strip()
        ):
            if outcome is None:
                raise ValueError("The retained learning summary is incomplete.")
            emit(
                console,
                "The retained summary is incomplete; showing the original receipt.",
            )
            emit(console, render_learning(outcome))
            return
        preparation = re.match(r"<!-- preparation revision 1 -->\n", remainder)
        if preparation:
            remainder = remainder[preparation.end() :]
        delivery = re.match(r"<!-- delivery revision ([0-9]+) -->\n", remainder)
        summary_revision = (
            int(preparation is not None),
            int(delivery[1]) if delivery else 0,
        )
        if (
            outcome is not None
            and (outcome.preparation_revision, outcome.delivery_revision)
            > summary_revision
        ):
            emit(console, render_learning(outcome))
            return
        emit(console, f"Original summary: {path}")
        if outcome is None:
            emit(console, "Summary is the only surviving learning copy.")
            source = _summary_path_from_plan(record, path)
        else:
            source = outcome.summary_path
        emit(console, _summary_for_terminal(section, source))
    elif outcome is not None:
        emit(console, render_learning(outcome))
    else:
        emit(console, "No learning report is retained for this run.")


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


def _summary_for_terminal(section: str, source: str | None) -> str:
    body = section.partition("<!-- report format 2 -->\n")[2].removesuffix(LEARNING_END)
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

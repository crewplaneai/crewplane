"""Reopen the original run without recompiling or mutating project memory."""

import re
from contextlib import suppress
from pathlib import Path

from rich.console import Console

from crewplane.architecture.contracts.run_summary import (
    LEARNING_END,
    LEARNING_START,
    split_learning_summary,
)
from crewplane.architecture.safe_file_reads import read_contained_bytes
from crewplane.artifacts.memory.publication_journal import read_journal
from crewplane.artifacts.memory.publication_locations import (
    DuplicateLocations,
    duplicate_paths,
    verify_duplicate_locations,
)
from crewplane.artifacts.memory.publication_recovery import (
    finish_pending,
    reconcile_append,
)
from crewplane.artifacts.memory.receipts import extraction_attempt
from crewplane.artifacts.memory.reports import (
    RECEIPT,
    REPORT_LIMIT,
    merge_summary,
    read_attempt,
    read_outcome,
    retained_summary_path,
)
from crewplane.artifacts.memory.selections import read_memory_execution_plan
from crewplane.artifacts.run_history import RunHistoryRecord
from crewplane.core.memory.learning import LearningOutcome
from crewplane.core.memory.project import MEMORY_FILE, MEMORY_ROOT

from .learning_report import (
    emit,
    finalize_delivery,
    persist_receipt,
    recover_summary_outcome,
    render_learning,
)


def _read_summary(record: RunHistoryRecord, path: Path, repair: bool) -> str:
    relative = path.relative_to(record.run_dir).as_posix()
    try:
        data = read_contained_bytes(record.run_dir, relative, REPORT_LIMIT)
    except FileNotFoundError:
        if not repair:
            return ""
        from crewplane.cli.run.historical_summary import refresh_historical_run_summary

        plan = read_memory_execution_plan(record.run_dir)
        _match_plan(record, plan.run_id, plan.run_key_name, plan.workflow_signature)
        refresh_historical_run_summary(plan, record)
        data = read_contained_bytes(record.run_dir, relative, REPORT_LIMIT)
    return split_learning_summary(data.decode())[1]


def _inspect_summary(
    record: RunHistoryRecord,
    outcome: LearningOutcome | None,
    console: Console,
    repair: bool = True,
) -> tuple[Path, str] | None:
    try:
        path = retained_summary_path(record.run_dir)
        if outcome is not None and outcome.summary_path != str(path.absolute()):
            raise ValueError("Learning summary path does not match the original run.")
        return path, _read_summary(record, path, repair=repair and outcome is not None)
    except (ValueError, OSError):
        if repair:
            emit(
                console, "The original learning summary could not be read or repaired."
            )
        return None


def _match_plan(
    record: RunHistoryRecord, run_id: str, key: str, signature: str
) -> None:
    if (run_id, key, signature) != (
        record.manifest.run_id,
        record.manifest.run_key_name,
        record.manifest.workflow_signature,
    ):
        raise ValueError("Learning identity does not match the original run manifest.")


def _recover(
    project: Path, record: RunHistoryRecord, outcome: LearningOutcome
) -> LearningOutcome:
    try:
        journal = read_journal(record.results_dir)
        return reconcile_append(outcome, project, journal)
    except (ValueError, OSError) as error:
        unconfirmed = finish_pending(
            outcome, "save_unconfirmed", "inspect_before_copying"
        )
        memory_root = project / MEMORY_ROOT
        if isinstance(error, FileNotFoundError) and duplicate_paths(
            unconfirmed, memory_root
        ):
            with suppress(OSError, ValueError):
                return verify_duplicate_locations(project, unconfirmed)
        return DuplicateLocations(memory_root, {}).verify_outcome(unconfirmed)


def _read_receipt(record: RunHistoryRecord, console: Console) -> LearningOutcome | None:
    try:
        return read_outcome(record.results_dir)
    except (OSError, ValueError, RecursionError):
        emit(console, "The original learning receipt could not be read.")
        return None


async def historical_report(
    project: Path, record: RunHistoryRecord, console: Console
) -> None:
    """Display a retained run's learning report, repairing its copies if needed.

    Read-only fast paths skip the attempt lock. Repairs do not rerun learning
    or write project lessons. A timeout while acquiring or using the lock is
    reported to the console; invalid report identities can raise.
    """
    emit(
        console,
        f"Historical learning report for {record.run_dir.name}. 0 newly emitted proposals.",
    )
    outcome = _read_receipt(record, console)
    if outcome is None:
        _show_outcome(record, None, console)
        return
    receipt = (record.results_dir / RECEIPT).absolute()
    if outcome.receipt_path != str(receipt):
        relocated = _relocated_outcome(record, outcome, receipt)
        summary = _inspect_summary(record, relocated, console, repair=False)
        if summary is None or not _show_newer_summary(
            summary, outcome, console, relocated
        ):
            emit(console, render_learning(relocated))
        return
    if outcome.report_status != "prepared":
        _validate_outcome_identity(record, outcome)
        summary = _inspect_summary(record, outcome, console, repair=False)
        if summary is not None and summary[1] == (rendered := render_learning(outcome)):
            emit(console, rendered)
            return
    try:
        async with extraction_attempt(record.run_dir):
            outcome = _read_receipt(record, console)
            if outcome is None or outcome.report_status != "prepared":
                _show_outcome(record, outcome, console)
                return
            _repair_prepared_report(project, record, outcome, console)
    except TimeoutError:
        emit(
            console,
            "The original learning attempt is active. Reopen this report after it finishes.",
        )


def _repair_prepared_report(
    project: Path, record: RunHistoryRecord, outcome: LearningOutcome, console: Console
) -> None:
    _validate_outcome(record, outcome)
    summary = _inspect_summary(record, outcome, console)
    if summary is not None and _restore_receipt_from_summary(
        record, outcome, summary, console
    ):
        return
    if summary is None:
        restored = _restore_receipt(record, _recover(project, record, outcome), console)
        emit(console, render_learning(restored))
    else:
        finalize_delivery(
            record.run_dir,
            record.results_dir,
            _recover(project, record, outcome),
            console,
        )


def _restore_receipt_from_summary(
    record: RunHistoryRecord,
    outcome: LearningOutcome,
    summary: tuple[Path, str],
    console: Console,
) -> bool:
    """Return whether a verified summary supplied the displayed outcome.

    True includes a failed receipt write: the summary was displayed, so
    the caller must not fall back to journal recovery.
    """
    path, section = summary
    revision = _summary_revision(section, outcome)
    if not revision:
        return False
    recovered = recover_summary_outcome(section, outcome)
    if recovered is None:
        return False
    restored = _restore_receipt(record, recovered, console, revision)
    if restored.receipt_delivery == "finalized":
        _show_repaired_receipt(restored, console)
    else:
        emit(
            console,
            f"The summary retains the newer learning outcome: {path}\n{section}",
        )
    return True


def _relocated_outcome(
    record: RunHistoryRecord, outcome: LearningOutcome, receipt: Path
) -> LearningOutcome:
    """Resolve display paths without opening recorded absolute paths or taking a lock."""
    _validate_outcome_identity(record, outcome)
    if outcome.report_status != "finalized":
        raise ValueError("Learning receipt path does not match the original run.")
    summary = retained_summary_path(record.run_dir).absolute()
    if (
        _original_report_state(
            (receipt, summary), (Path(outcome.receipt_path), Path(outcome.summary_path))
        )
        is None
    ):
        raise ValueError("Learning report paths do not match the original run.")
    return _relocate_display_paths(outcome, receipt, summary)


def _original_report_state(
    current: tuple[Path, Path], stored: tuple[Path, Path]
) -> Path | None:
    state = current[0].parents[2]
    original_state = stored[0].parent.parent.parent
    if original_state.is_absolute() and all(
        original_state / path.relative_to(state) == original
        for path, original in zip(current, stored, strict=True)
    ):
        return original_state
    return None


def _relocate_manual_destination(
    target: Path, original_memory: Path, current_memory: Path
) -> Path | None:
    if (
        target.parent == original_memory
        and target.name.casefold() == MEMORY_FILE.casefold()
    ):
        return current_memory / target.name
    return None


def _relocate_display_paths(
    outcome: LearningOutcome, receipt: Path, summary: Path
) -> LearningOutcome:
    original_memory = Path(outcome.receipt_path).parents[2].parent / MEMORY_ROOT
    relocated_memory = receipt.parents[2].parent / MEMORY_ROOT
    return outcome.model_copy(
        update={
            "receipt_path": str(receipt),
            "summary_path": str(summary),
            "proposals": tuple(
                proposal.model_copy(update={"intended_path": str(destination)})
                if proposal.disposition in {"unsaved", "save_unconfirmed"}
                and (
                    destination := _relocate_manual_destination(
                        Path(proposal.intended_path), original_memory, relocated_memory
                    )
                )
                is not None
                else proposal
                for proposal in outcome.proposals
            ),
        }
    )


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


def _validate_outcome(record: RunHistoryRecord, outcome: LearningOutcome) -> None:
    _validate_outcome_identity(record, outcome)
    if outcome.receipt_path != str((record.results_dir / RECEIPT).absolute()):
        raise ValueError("Learning receipt path does not match the original run.")


def _restored_outcome(
    outcome: LearningOutcome, summary_revision: int
) -> LearningOutcome:
    return outcome.model_copy(
        update={
            "report_status": "finalized" if summary_revision else "partial",
            "receipt_delivery": "finalized",
            "summary_delivery": "finalized" if summary_revision else "failed",
            "delivery_revision": max(0, summary_revision - 1),
        }
    )


def _restore_receipt(
    record: RunHistoryRecord,
    outcome: LearningOutcome,
    console: Console,
    summary_revision: int = 0,
) -> LearningOutcome:
    recovered = _restored_outcome(outcome, summary_revision)
    if persist_receipt(record.results_dir, recovered):
        return recovered
    emit(
        console,
        f"The learning receipt could not be repaired at {outcome.receipt_path}.",
    )
    return recovered.model_copy(
        update={"receipt_delivery": "failed", "report_status": "failed"}
    )


def _show_repaired_receipt(outcome: LearningOutcome, console: Console) -> None:
    emit(console, f"Learning receipt repaired at {outcome.receipt_path}.")
    emit(console, render_learning(outcome))


def _relocate_summary_instructions(
    record: RunHistoryRecord, summary: Path, section: str
) -> str:
    paths = re.search(
        r"(?m)^Receipt: \S+ (.+)\nSummary: \S+ (.+)$",
        section.partition("\n### ")[0],
    )
    if paths is None:
        return section
    receipt = (record.results_dir / RECEIPT).absolute()
    original_state = _original_report_state(
        (receipt, summary.absolute()), (Path(paths[1]), Path(paths[2]))
    )
    if original_state is None or original_state == receipt.parents[2]:
        return section
    original_memory = original_state.parent / MEMORY_ROOT
    current_memory = receipt.parents[2].parent / MEMORY_ROOT

    def relocate(match: re.Match[str]) -> str:
        if (path := match["destination"]) is None:
            return match[0]
        destination = _relocate_manual_destination(
            Path(path), original_memory, current_memory
        )
        return (
            match[0]
            if destination is None
            else match[0].replace(path, str(destination))
        )

    # Consume fenced proposal Markdown as a unit to preserve the complete payload.
    return re.sub(
        r"(?ms)^(?P<fence>`{3,})markdown\n.*?^(?P=fence)$"
        r"|^Intended destination: (?P<destination>[^\n]+)\n"
        r"(?:Inspect (?P=destination) before copying this lesson\.|"
        r"To apply manually, review and copy the complete lesson to (?P=destination)\.)$",
        relocate,
        section,
    )


def _show_outcome(
    record: RunHistoryRecord, outcome: LearningOutcome | None, console: Console
) -> None:
    if outcome is not None:
        _validate_outcome(record, outcome)
    inspected = _inspect_summary(record, outcome, console)
    if inspected is None:
        if outcome is not None:
            emit(console, render_learning(outcome))
        return
    if outcome is None:
        _show_summary_only(record, inspected, console)
        return
    if _show_newer_summary(inspected, outcome, console):
        return
    summary, section = inspected
    rendered = render_learning(outcome)
    if section != rendered:
        try:
            merge_summary(
                summary,
                learning=rendered,
                expected_learning=section,
                stages=record.run_dir,
            )
        except (ValueError, OSError):
            emit(
                console,
                f"Historical learning section could not be repaired at {summary}.",
            )
    emit(console, rendered)


def _show_summary_only(
    record: RunHistoryRecord, inspected: tuple[Path, str], console: Console
) -> None:
    summary, section = inspected
    if not section:
        emit(console, "No learning report is retained for this run.")
        return
    identity = read_attempt(record.run_dir)
    _match_plan(
        record, identity.run_id, identity.artifact_key, identity.workflow_signature
    )
    marker = f"<!-- attempt {identity.attempt_id} "
    header = section.removeprefix(LEARNING_START).partition("\n")[0]
    valid_headers = {
        marker + status + " -->"
        for status in ("prepared", "finalized", "partial", "failed")
    }
    if header not in valid_headers or not section.endswith(LEARNING_END):
        raise ValueError("Learning summary does not match the original attempt.")
    section = _relocate_summary_instructions(record, summary, section)
    emit(console, f"Summary is the only surviving learning copy: {summary}\n{section}")


def _show_newer_summary(
    inspected: tuple[Path, str],
    outcome: LearningOutcome,
    console: Console,
    relocated: LearningOutcome | None = None,
) -> bool:
    summary, section = inspected
    revision = _summary_revision(section, outcome)
    if revision <= outcome.delivery_revision:
        return False
    recovered = recover_summary_outcome(section, outcome)
    if recovered is None:
        emit(
            console,
            f"The newer learning section at {summary} could not be verified. "
            f"Showing the retained receipt.\n{render_learning(relocated or outcome)}",
        )
        return True
    if (
        recovered.receipt_delivery == "failed"
        and _restored_outcome(recovered, revision) == outcome
    ):
        _show_repaired_receipt(relocated or outcome, console)
        return True
    if relocated is not None:
        recovered = _relocate_display_paths(
            recovered, Path(relocated.receipt_path), summary
        )
    emit(
        console,
        f"The summary retains the newer learning outcome at {summary}.\n"
        f"{render_learning(recovered)}",
    )
    return True


def _summary_revision(section: str, outcome: LearningOutcome) -> int:
    marker = LEARNING_START + f"<!-- attempt {outcome.identity.attempt_id} "
    if not section.startswith((marker + "finalized -->\n", marker + "partial -->\n")):
        return 0
    revision_line = section[len(LEARNING_START) :].split("\n", 2)[1]
    prefix, suffix = "<!-- delivery revision ", " -->"
    if revision_line.startswith(prefix) and revision_line.endswith(suffix):
        revision = revision_line.removeprefix(prefix).removesuffix(suffix)
        if revision.isascii() and revision.isdecimal() and len(revision) <= 9:
            return int(revision)
    return 0

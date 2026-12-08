"""Presentation and independent delivery of one complete learning payload."""

import json
import os
import re
import stat
import sys
from io import TextIOWrapper
from pathlib import Path
from typing import IO, TypeGuard

from rich.console import Console

from crewplane.architecture.contracts.run_summary import LEARNING_END, LEARNING_START
from crewplane.artifacts.memory.reports import merge_summary, save_outcome
from crewplane.core.memory.learning import LearningOutcome, Proposal

from .rendering import terminal_text

_RECOVERY_PREFIX = "<!-- receipt recovery "
_RECEIPT_METADATA_FAILURE = "receipt delivery metadata"
_SUMMARY_STATE = {
    "organization_status",
    "organization_reason",
    "index_status",
    "report_status",
    "receipt_delivery",
    "summary_delivery",
    "prepared_copies",
    "delivery_errors",
    "delivery_revision",
    "terminal_delivery",
}
_PROPOSAL_STATE = {"disposition", "reason", "actual_paths"}


def _receipt_recovery_marker(outcome: LearningOutcome) -> str:
    has_prepared_receipt = (
        outcome.receipt_delivery == "failed" and "receipt" in outcome.prepared_copies
    )
    if outcome.report_status != "partial" or not (
        has_prepared_receipt or _RECEIPT_METADATA_FAILURE in outcome.delivery_errors
    ):
        return ""
    # The older receipt already holds the complete proposal payload.
    state = outcome.model_dump(mode="json", include=_SUMMARY_STATE)
    state["proposals"] = [
        proposal.model_dump(mode="json", include=_PROPOSAL_STATE)
        for proposal in outcome.proposals
    ]
    encoded = json.dumps(state, separators=(",", ":")).replace(">", r"\u003e")
    return f"{_RECOVERY_PREFIX}{encoded} -->\n"


def recover_summary_outcome(
    section: str, receipt: LearningOutcome
) -> LearningOutcome | None:
    """Recover a candidate only if it reproduces the retained summary section."""
    lines = section.removeprefix(LEARNING_START).split("\n", 3)
    if len(lines) < 4 or not lines[2].startswith(_RECOVERY_PREFIX):
        if receipt.delivery_revision != 1:
            return None
        # The first summary write only updates the summary delivery status.
        finalized = receipt.model_copy(
            update={"summary_delivery": "finalized", "delivery_revision": 2}
        )
        if render_learning(finalized, for_summary=True) == section:
            return finalized
        return None
    recovered = _decode_summary_recovery(lines[2], receipt)
    if recovered is None:
        return None
    # A failed final receipt can leave the summary as the only copy of the save outcome.
    if recovered.receipt_delivery == "failed" and section.endswith(
        LEARNING_END.removesuffix("\n")
    ):
        section += "\n"
    return (
        recovered if render_learning(recovered, for_summary=True) == section else None
    )


def _decode_summary_recovery(
    marker: str, receipt: LearningOutcome
) -> LearningOutcome | None:
    try:
        state = json.loads(marker.removeprefix(_RECOVERY_PREFIX).removesuffix(" -->"))
        if not isinstance(state, dict):
            return None
        proposals = state.pop("proposals", None)
        if (
            state.keys() != _SUMMARY_STATE
            or not isinstance(proposals, list)
            or any(
                not isinstance(fields, dict) or fields.keys() != _PROPOSAL_STATE
                for fields in proposals
            )
        ):
            return None
        data = receipt.model_dump()
        data.update(state)
        data["proposals"] = [
            {**proposal.model_dump(), **fields}
            for proposal, fields in zip(receipt.proposals, proposals, strict=True)
        ]
        return LearningOutcome.model_validate(data)
    except (ValueError, RecursionError):
        return None


def message(outcome: LearningOutcome) -> str:
    counts = outcome.counts()
    if outcome.extraction_status == "skipped":
        return f"Learning skipped {outcome.extraction_reason}. 0 new proposals await review."
    if outcome.extraction_status == "failed":
        return (
            f"Learning failed: {outcome.extraction_reason}. 0 new proposals await review. "
            "No new validated proposals were produced. The workflow's recorded result is unchanged."
        )
    if not counts["new_proposal_count"]:
        duplicate = (
            " All extracted lessons were already present."
            if counts["duplicate_count"]
            else ""
        )
        return (
            "Extraction completed. No new lesson proposed. 0 new proposals await review."
            + duplicate
        )
    number = counts["new_proposal_count"]
    locations = sorted(
        {
            path
            for p in outcome.proposals
            if p.disposition == "saved"
            for path in p.actual_paths
        }
    )
    if counts["saved_count"] == number:
        if any(p.current_location_unconfirmed for p in outcome.proposals):
            return f"{number} new proposals for review. {number} new lessons saved automatically. Some current locations could not be confirmed."
        return f"{number} new proposals for review. {number} new lessons saved automatically to {', '.join(locations)} and active for future runs."
    if outcome.report_status == "prepared":
        return f"{number} new proposals for review. Saving is pending."
    return f"{number} new proposals for review: {counts['saved_count']} saved, {counts['unsaved_count']} not saved, {counts['unconfirmed_count']} unconfirmed."


def _proposal_lines(proposal: Proposal, prepared: bool) -> list[str]:
    fence = "`" * max(
        3,
        1 + max((len(run) for run in re.findall(r"`+", proposal.markdown)), default=0),
    )
    lines = [
        f"### {proposal.title}",
        f"Proposal {proposal.proposal_id}",
        f"Disposition: {proposal.disposition} {proposal.reason}".rstrip(),
        f"Intended destination: {proposal.intended_path}",
    ]
    if proposal.duplicate_of is not None:
        lines.append(f"Matches proposal {proposal.duplicate_of}")
    location_label = (
        "Baseline duplicate location"
        if prepared and proposal.disposition == "duplicate"
        else "Confirmed location"
    )
    lines.extend(f"{location_label}: {path}" for path in proposal.actual_paths)
    if proposal.current_location_unconfirmed:
        lines.extend(
            (
                f"Confirmed append: {proposal.intended_path}",
                "Current location could not be confirmed.",
            )
        )
    elif proposal.disposition == "save_unconfirmed":
        lines.append(f"Inspect {proposal.intended_path} before copying this lesson.")
    elif proposal.disposition == "unsaved":
        lines.append(
            f"To apply manually, review and copy the complete lesson to {proposal.intended_path}."
        )
    return [*lines, "", fence + "markdown", proposal.markdown, fence, ""]


def render_learning(outcome: LearningOutcome, for_summary: bool = False) -> str:
    counts = outcome.counts()
    lines = [
        message(outcome),
        f"Validated lessons: {counts['validated_extracted_count']}. Duplicates: {counts['duplicate_count']}. Confirmed saves: {counts['saved_count']}. Unsaved: {counts['unsaved_count']}. Unconfirmed: {counts['unconfirmed_count']}. Manual actions: {counts['manual_action_count']}.",
        f"Learning attempt: {outcome.identity.attempt_id}",
        f"Report status: {outcome.report_status}",
        f"Extraction: {outcome.extraction_status} ({outcome.extraction_reason_code})",
        f"Organization: {outcome.organization_status} {outcome.organization_reason}".rstrip(),
        f"Index: {outcome.index_status}",
        f"Receipt: {outcome.receipt_delivery} {outcome.receipt_path}",
        f"Summary: {outcome.summary_delivery} {outcome.summary_path}",
        f"Terminal: {outcome.terminal_delivery}",
    ]
    if outcome.prepared_copies:
        lines.append("Prepared copies: " + ", ".join(outcome.prepared_copies))
    if outcome.delivery_errors:
        lines.append("Delivery failures: " + ", ".join(outcome.delivery_errors))
    if outcome.child_artifact:
        lines.append(f"Extraction artifact: {outcome.child_artifact}")
    for proposal in outcome.proposals:
        lines.extend(
            ("", *_proposal_lines(proposal, outcome.report_status == "prepared"))
        )
    return (
        LEARNING_START
        + f"<!-- attempt {outcome.identity.attempt_id} {outcome.report_status} -->\n"
        + (
            f"<!-- delivery revision {outcome.delivery_revision} -->\n"
            if outcome.delivery_revision
            else ""
        )
        + (_receipt_recovery_marker(outcome) if for_summary else "")
        + "\n".join(lines)
        + LEARNING_END
    )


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
    stages: Path, result_dir: Path, outcome: LearningOutcome, console: Console
) -> LearningOutcome:
    """Attempt all three copies independently and return their observed state.

    The receipt and summary can predate observations from later copies.
    """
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
    if emit(console, render_learning(current)):
        return current.model_copy(
            update={
                "terminal_delivery": "emitted",
                "prepared_copies": (*current.prepared_copies, "terminal"),
            }
        )
    return current.model_copy(
        update={
            "terminal_delivery": "failed",
            "delivery_errors": (*current.delivery_errors, "terminal preparation"),
        }
    )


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
        emit(
            console,
            f"Learning summary delivery metadata could not be updated at {delivered.summary_path}.",
        )
    return delivered

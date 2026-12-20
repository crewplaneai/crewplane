"""One compact visible report shared by the terminal and retained summary."""

import re
from collections import defaultdict
from pathlib import Path

from crewplane.core.memory.learning import LearningOutcome, Proposal
from crewplane.core.memory.markdown import MAX_EXPANDED_SECTION_BYTES
from crewplane.core.memory.markdown_delivery import inline_evidence_links
from crewplane.core.memory.models import PARTIAL_VERIFICATION
from crewplane.observability.run_summary.markdown_links import markdown_text

from .rendering import terminal_text


def message(outcome: LearningOutcome) -> str:
    counts = outcome.counts()
    if outcome.extraction_status == "skipped":
        reason = {
            "learning_disabled": "because project memory learning is disabled",
            "no_eligible_evidence": "because this run had no eligible evidence",
        }.get(outcome.extraction_reason_code, outcome.extraction_reason)
        return f"Learning skipped {reason.rstrip('.')} .".replace(" .", ".")
    if outcome.extraction_status == "failed":
        return f"Learning failed. {outcome.extraction_reason}" + (
            "" if outcome.extraction_reason.endswith((".", "!", "?")) else "."
        )
    if not outcome.proposals:
        return "Learning completed. No new lessons."
    present = sum(
        p.disposition == "duplicate" and bool(p.actual_paths) for p in outcome.proposals
    )
    if present == len(outcome.proposals):
        number = present
        return "Learning completed. " + (
            "This lesson already exists in project memory."
            if number == 1
            else "Both lessons already exist in project memory."
            if number == 2
            else f"All {number} lessons already exist in project memory."
        )
    if any(p.disposition == "pending" for p in outcome.proposals):
        return f"{len(outcome.proposals)} proposals. Saving is pending."
    repeats = sum(
        p.duplicate_of is not None and not p.actual_paths for p in outcome.proposals
    )
    labels = (
        (counts["added_count"], "added"),
        (counts["updated_count"], "updated"),
        (counts["unsaved_count"], "unsaved"),
        (counts["unconfirmed_count"], "write unconfirmed"),
        (present, "already present"),
        (
            counts["duplicate_count"] - present - repeats,
            "duplicate location unconfirmed",
        ),
        (repeats, "repeated proposal" if repeats == 1 else "repeated proposals"),
    )
    totals = ", ".join(f"{count} {label}" for count, label in labels if count)
    return f"{len(outcome.proposals)} proposals. {totals}."


def _fence(markdown: str) -> str:
    return "`" * max(
        3, 1 + max((len(run) for run in re.findall(r"`+", markdown)), default=0)
    )


def _markdown_block(markdown: str) -> str:
    fence = _fence(markdown)
    return f"{fence}markdown\n{markdown}\n{fence}"


def display_markdown(source: str, body: str, destination: str) -> str:
    try:
        _, rendered = inline_evidence_links(
            source, body, {}, MAX_EXPANDED_SECTION_BYTES, destination
        )
        return rendered
    except ValueError:
        # Delivery formatting cannot undo a confirmed write or hide the recovery
        # text. Keep original references literal and state their coordinate system.
        return (
            f"Link-aware display unavailable; original Markdown from {source}:\n\n"
            + _markdown_block(body)
        )


def _confirmed_lesson(proposal: Proposal, destination: str) -> str:
    markdown = proposal.markdown
    source = proposal.intended_path
    if proposal.organized_markdown is not None and len(proposal.actual_paths) == 1:
        markdown = proposal.organized_markdown
        source = proposal.actual_paths[0]
    return display_markdown(source, markdown, destination)


def _recovery(proposal: Proposal, destination: str, shown_targets: set[str]) -> str:
    heading = (
        "Write unconfirmed"
        if proposal.disposition == "save_unconfirmed"
        else "Not saved"
    )
    if proposal.disposition == "pending":
        heading = "Pending"
    lines = [f"### {heading}: {markdown_text(proposal.title)}"]
    if not proposal.conflicting_sections or any(
        section.path == proposal.source_path
        for section in proposal.conflicting_sections
    ):
        lines.append(f"Intended file: {proposal.intended_path}")
    target = proposal.target
    memory_root = Path(proposal.intended_path).parent
    if target is not None and proposal.conflicting_sections:
        memory_root = Path(proposal.intended_path).parents[
            len(Path(target.path).parts) - 1
        ]
        lines.append("Review all matching copies before replacing this rule.")
    elif target is not None:
        target_label = " / ".join(target.headings) or target.path
        lines.append(
            f"At extraction, the original bullet was in {target_label} (line {target.line})."
        )
        lines.append(
            "Action: resolve the conflicting decision before editing this rule."
            if proposal.reason == "conflicting_replacement"
            else "Action: replace the bullet only if you find an exact match for its text."
        )
        if target.section_id in shown_targets:
            lines.append("Original bullet shown above for this section.")
        else:
            lines.append("Original bullet\n\n" + _markdown_block(target.markdown))
            shown_targets.add(target.section_id)
    elif proposal.conflicting_sections:
        lines.append(
            "Action: resolve the conflict and edit the affected Markdown directly."
        )
    else:
        lines.append("Action: add this complete lesson after reviewing it.")
    if proposal.disposition in {"save_unconfirmed", "pending"}:
        lines.append(
            "Inspect the intended file before copying: this report does not establish that the write finished."
        )
    if proposal.reason:
        lines.append("Reason: " + proposal.reason.replace("_", " "))
    if proposal.comparison.explanation:
        lines.append(proposal.comparison.explanation)
    for section in proposal.conflicting_sections:
        source = str(memory_root / section.path)
        content = "\n\n".join(
            p for p in (section.scope, section.markdown, section.references) if p
        )
        content = display_markdown(source, content, destination)
        label = (
            "Location unconfirmed. Guidance at extraction"
            if section.location_unconfirmed
            else "Current guidance"
        )
        lines.append(f"{label} in {source} (line {section.line})\n\n{content}")
    if proposal.comparison.missing_decision:
        lines.append("Decision needed: " + proposal.comparison.missing_decision)
    return "\n\n".join((*lines, _markdown_block(proposal.markdown)))


def _delivery_notes(outcome: LearningOutcome) -> list[str]:
    errors = outcome.delivery_errors
    notes = []
    issues = [outcome.permission_issue] if outcome.permission_issue else []
    if outcome.interrupted_replacements and "interrupted" not in issues:
        issues.append("interrupted")
    for issue in issues:
        notes.append(
            {
                "unavailable": "Crewplane could not safely read local memory permissions. Inspect .crewplane/memory-state/permissions.json before saving.",
                "revocation_failed": "Crewplane could not confirm removal of old permissions. The affected Markdown write was stopped.",
                "grant_failed": "The Markdown save was confirmed, but Crewplane could not save new permissions. Review future edits manually.",
                "interrupted": "Publication was interrupted. Crewplane issued no new permissions for the interrupted operation. Automatic editing is unavailable for the affected lessons. Review the files manually.",
                "grant_unconfirmed": "The Markdown save was confirmed. Crewplane could not verify which new permissions survived.",
                "grant_sync_failed": "New permissions were readable after a storage error. Their durability is uncertain.",
                "capacity_limit": "The 1 MiB permission limit prevented new grants. Existing permissions and confirmed Markdown saves are unchanged.",
            }[issue]
        )
    if outcome.permission_retirement_failed:
        context = (
            " during recovery" if outcome.permission_issue == "interrupted" else ""
        )
        notes.append(
            f"Crewplane could not retire old permissions{context}. "
            "Inspect .crewplane/memory-state/permissions.json before restoring earlier Markdown."
        )
    if "summary preparation" in errors:
        notes.append(
            "Memory saving did not start because Crewplane could not write this run's summary."
        )
    if "receipt preparation" in errors:
        notes.append(
            "Memory saving did not start because Crewplane could not write this run's learning receipt."
        )
    if "summary finalization" in errors:
        notes.append(
            f"The run summary could not be updated at {outcome.summary_path}; its prepared copy remains a recovery record if available."
        )
    if "receipt finalization" in errors:
        notes.append(
            f"The learning receipt could not be finalized at {outcome.receipt_path}."
        )
    for channel in ("receipt", "summary"):
        if f"{channel} delivery metadata" in errors:
            path = (
                outcome.receipt_path if channel == "receipt" else outcome.summary_path
            )
            notes.append(
                f"Learning {channel} delivery metadata could not be updated at {path}."
            )
    if outcome.terminal_delivery == "failed":
        notes.append("Terminal delivery failed.")
        if outcome.summary_delivery == "finalized":
            notes.append(f"The final report is saved at {outcome.summary_path}.")
    if errors:
        copies = []
        if outcome.summary_delivery in {"prepared", "finalized"}:
            copies.append(f"Summary: {outcome.summary_path}")
        if outcome.receipt_delivery in {"prepared", "finalized"}:
            copies.append(f"Receipt: {outcome.receipt_path}")
        notes.extend(copies)
    return notes


def _summary_diagnostic(detail: str) -> str:
    return "&#9;".join(
        markdown_text(part) for part in terminal_text(detail).split("\t")
    )


def render_body(outcome: LearningOutcome, for_summary: bool = False) -> str:
    destination = outcome.summary_path if for_summary else ""
    headline = message(outcome)
    if outcome.extraction_status == "failed":
        if outcome.child_artifact:
            headline += f"\nExtractor artifact: {outcome.child_artifact}"
        if for_summary:
            headline = _summary_diagnostic(headline)
    parts = [headline]
    if outcome.reevaluation_failure:
        detail = f"Reevaluation failed. {outcome.reevaluation_failure}"
        if outcome.reevaluation_artifact:
            detail += f"\n\nReevaluation artifact: {outcome.reevaluation_artifact}"
        parts.append(_summary_diagnostic(detail) if for_summary else detail)
    groups: dict[tuple[tuple[str, ...], str], list[Proposal]] = defaultdict(list)
    shown_targets: set[str] = set()

    def warning_key(proposal: Proposal) -> str:
        return (
            proposal.verification_group_id
            or proposal.equivalent_section_digest
            or proposal.proposal_id
        )

    # Place a shared warning beside the confirmed save when one exists.
    warning_owners: dict[str, str] = {}
    for proposal in outcome.proposals:
        if proposal.duplicate_of or PARTIAL_VERIFICATION not in proposal.qualifications:
            continue
        key = warning_key(proposal)
        if proposal.disposition == "saved" or key not in warning_owners:
            warning_owners[key] = proposal.proposal_id

    def warn(proposal: Proposal) -> None:
        if warning_owners.get(warning_key(proposal)) == proposal.proposal_id:
            parts.append(PARTIAL_VERIFICATION)

    for proposal in outcome.proposals:
        if proposal.disposition == "saved":
            locations = (
                proposal.actual_paths
                or proposal.last_confirmed_paths
                or (proposal.intended_path,)
            )
            groups[locations, proposal.operation].append(proposal)
        elif proposal.disposition != "duplicate":
            parts.append(_recovery(proposal, destination, shown_targets))
        elif proposal.reason == "already_present" and proposal.actual_paths:
            parts.append(
                "Proposed lesson matches guidance in "
                + ", ".join(proposal.actual_paths)
            )
            parts.append(_confirmed_lesson(proposal, destination))
        elif not proposal.actual_paths and proposal.duplicate_of is None:
            parts.append(
                f"### Location unconfirmed: {markdown_text(proposal.title)}\n\n"
                + _markdown_block(proposal.markdown)
            )
        if proposal.disposition != "saved" and proposal.duplicate_of is None:
            warn(proposal)
    mixed_operations = len({operation for _, operation in groups}) > 1
    for (paths, operation), proposals in groups.items():
        label = "Saved in "
        if mixed_operations:
            label = "Updated in " if operation == "update" else "Added to "
        parts.append(label + ", ".join(paths))
        for proposal in proposals:
            parts.append(_confirmed_lesson(proposal, destination))
            warn(proposal)
            if proposal.current_location_unconfirmed:
                parts.append(
                    "This save was confirmed at the last recorded location; its current location is uncertain."
                )
    if outcome.organization_status in {"deferred", "failed", "unconfirmed"}:
        parts.append("Memory organization: " + outcome.organization_reason)
    if outcome.index_status == "failed":
        parts.append(
            "Memory index refresh failed; confirmed Markdown saves are unchanged."
        )
    parts.extend(_delivery_notes(outcome))
    return "\n\n".join(parts)

"""One compact visible report shared by the terminal and retained summary."""

from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING

from crewplane.core.memory.markdown import MAX_EXPANDED_SECTION_BYTES
from crewplane.core.memory.markdown_delivery import inline_evidence_links
from crewplane.core.memory.models import PARTIAL_VERIFICATION
from crewplane.observability.run_summary.markdown_links import markdown_text

from .rendering import terminal_text

if TYPE_CHECKING:
    from crewplane.core.memory.learning import LearningCounts, LearningOutcome, Proposal
    from crewplane.core.memory.lesson_comparison import SectionRevision

    type _SavedProposalGroups = dict[tuple[tuple[str, ...], str], list[Proposal]]


def message(outcome: LearningOutcome) -> str:
    """Summarize extraction status, pending saves or completed proposal counts."""
    counts = outcome.counts()
    if outcome.extraction_status == "skipped":
        reason = {
            "no_eligible_evidence": "because this run had no eligible evidence",
        }.get(outcome.extraction_reason_code, outcome.extraction_reason)
        return f"Learning skipped {reason.rstrip('.')}."
    if outcome.extraction_status == "failed":
        return f"Learning failed. {outcome.extraction_reason}" + (
            "" if outcome.extraction_reason.endswith((".", "!", "?")) else "."
        )
    return _proposal_summary(outcome.proposals, counts)


def _proposal_summary(proposals: tuple[Proposal, ...], counts: LearningCounts) -> str:
    if not proposals:
        return "Learning completed. No new lessons."
    present = sum(
        p.disposition == "duplicate" and bool(p.actual_paths) for p in proposals
    )
    if present == len(proposals):
        if present == 1:
            return "Learning completed. This lesson already exists in project memory."
        if present == 2:
            return "Learning completed. Both lessons already exist in project memory."
        return f"Learning completed. All {present} lessons already exist in project memory."
    if any(p.disposition == "pending" for p in proposals):
        return f"{len(proposals)} proposals. Saving is pending."
    repeats = sum(p.duplicate_of is not None and not p.actual_paths for p in proposals)
    totals = _format_proposal_counts(counts, present, repeats)
    return f"{len(proposals)} proposals. {totals}."


def _format_proposal_counts(counts: LearningCounts, present: int, repeats: int) -> str:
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
    return ", ".join(f"{count} {label}" for count, label in labels if count)


def _fence(markdown: str) -> str:
    return "`" * max(
        3, 1 + max((len(run) for run in re.findall(r"`+", markdown)), default=0)
    )


def _markdown_block(markdown: str) -> str:
    fence = _fence(markdown)
    return f"{fence}markdown\n{markdown}\n{fence}"


def display_markdown(source: str, body: str, destination: str) -> str:
    """Rebase links from source to the summary path, or use "" for the terminal.

    If link expansion raises ValueError, name the source and fence the complete
    original Markdown so the lesson can still be copied.
    """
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


def _original_bullet(target: SectionRevision, shown_targets: set[str]) -> str:
    if target.section_id in shown_targets:
        return "Original bullet shown above for this section."
    original = "Original bullet\n\n" + _markdown_block(target.markdown)
    shown_targets.add(target.section_id)
    return original


def _recovery_instructions(proposal: Proposal, shown_targets: set[str]) -> list[str]:
    target = proposal.target
    if proposal.conflicting_sections:
        if target is not None:
            return ["Review all matching copies before replacing this rule."]
        return ["Action: resolve the conflict and edit the affected Markdown directly."]
    if target is None:
        return ["Action: add this complete lesson after reviewing it."]

    target_label = " / ".join(target.headings) or target.path
    action = (
        "Action: resolve the conflicting decision before editing this rule."
        if proposal.reason == "conflicting_replacement"
        else "Action: replace the bullet only if you find an exact match for its text."
    )
    return [
        f"At extraction, the original bullet was in {target_label} (line {target.line}).",
        action,
        _original_bullet(target, shown_targets),
    ]


def _conflicting_guidance(proposal: Proposal, destination: str) -> list[str]:
    if not proposal.conflicting_sections:
        return []
    intended = Path(proposal.intended_path)
    memory_root = intended.parent
    if proposal.target is not None:
        memory_root = intended.parents[len(Path(proposal.target.path).parts) - 1]
    lines = []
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
    return lines


def _reason_text(reason: str) -> str:
    prefix = "verification_required_for_"
    if reason.startswith(prefix):
        target = " ".join(terminal_text(reason.removeprefix(prefix)).splitlines())
        target = target.replace("`", "\\u0060")
        return f"Could not verify `{target}` from the cited evidence."
    return reason.replace("_", " ")


def _verification_notes(proposal: Proposal) -> list[str]:
    if proposal.verification == "agent_reported":
        return ["Verification relies on an agent-reported result."]
    if proposal.verification == "independent":
        return ["Crewplane independently verified the cited checks."]
    return []


def _recovery(proposal: Proposal, destination: str, shown_targets: set[str]) -> str:
    heading = {
        "save_unconfirmed": "Write unconfirmed",
        "pending": "Pending",
    }.get(proposal.disposition, "Not saved")
    lines = [f"### {heading}: {markdown_text(proposal.title)}"]
    if not proposal.conflicting_sections or any(
        section.path == proposal.source_path
        for section in proposal.conflicting_sections
    ):
        lines.append(f"Intended file: {proposal.intended_path}")
    lines.extend(_recovery_instructions(proposal, shown_targets))
    if proposal.disposition in {"save_unconfirmed", "pending"}:
        lines.append(
            "Inspect the intended file before copying: this report does not establish that the write finished."
        )
    if proposal.reason:
        lines.append("Reason: " + _reason_text(proposal.reason))
    lines.extend(_verification_notes(proposal))
    if proposal.comparison.explanation:
        lines.append(proposal.comparison.explanation)
    lines.extend(_conflicting_guidance(proposal, destination))
    if proposal.comparison.missing_decision:
        lines.append("Decision needed: " + proposal.comparison.missing_decision)
    return "\n\n".join((*lines, _markdown_block(proposal.markdown)))


_PERMISSION_NOTICES = {
    "unavailable": "Crewplane could not safely read local memory permissions. Inspect .crewplane/memory-state/permissions.json before saving.",
    "revocation_failed": "Crewplane could not confirm removal of old permissions. The affected Markdown write was stopped.",
    "grant_failed": "The Markdown save was confirmed, but Crewplane could not save new permissions. Review future edits manually.",
    "interrupted": "Publication was interrupted. Crewplane issued no new permissions for the interrupted operation. Automatic editing is unavailable for the affected lessons. Review the files manually.",
    "grant_unconfirmed": "The Markdown save was confirmed. Crewplane could not verify which new permissions survived.",
    "grant_sync_failed": "New permissions were readable after a storage error. Their durability is uncertain.",
    "capacity_limit": "The 1 MiB permission limit prevented new grants. Existing permissions and confirmed Markdown saves are unchanged.",
}


def _permission_notes(outcome: LearningOutcome) -> list[str]:
    notes = []
    if outcome.permission_issue:
        notes.append(_PERMISSION_NOTICES[outcome.permission_issue])
    if outcome.interrupted_replacements and outcome.permission_issue != "interrupted":
        notes.append(_PERMISSION_NOTICES["interrupted"])
    if outcome.permission_retirement_failed:
        context = (
            " during recovery" if outcome.permission_issue == "interrupted" else ""
        )
        notes.append(
            f"Crewplane could not retire old permissions{context}. "
            "Inspect .crewplane/memory-state/permissions.json before restoring earlier Markdown."
        )
    return notes


def _publication_notes(outcome: LearningOutcome) -> list[str]:
    errors = outcome.delivery_errors
    notes = []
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
    return notes


def _channel_notes(outcome: LearningOutcome) -> list[str]:
    notes = []
    for channel, path in (
        ("receipt", outcome.receipt_path),
        ("summary", outcome.summary_path),
    ):
        if f"{channel} delivery metadata" in outcome.delivery_errors:
            notes.append(
                f"Learning {channel} delivery metadata could not be updated at {path}."
            )
    if outcome.terminal_delivery == "failed":
        notes.append("Terminal delivery failed.")
        if outcome.summary_delivery == "finalized":
            notes.append(f"The final report is saved at {outcome.summary_path}.")
    return notes


def _delivery_notes(outcome: LearningOutcome) -> list[str]:
    notes = _permission_notes(outcome)
    notes.extend(_publication_notes(outcome))
    notes.extend(_channel_notes(outcome))
    if outcome.delivery_errors:
        if outcome.summary_delivery in {"prepared", "finalized"}:
            notes.append(f"Summary: {outcome.summary_path}")
        if outcome.receipt_delivery in {"prepared", "finalized"}:
            notes.append(f"Receipt: {outcome.receipt_path}")
    return notes


def _summary_diagnostic(detail: str) -> str:
    return "&#9;".join(
        markdown_text(part) for part in terminal_text(detail).split("\t")
    )


def _diagnostics(outcome: LearningOutcome, for_summary: bool) -> list[str]:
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
    return parts


def _warning_owners(proposals: tuple[Proposal, ...]) -> set[str]:
    """Prefer the last confirmed save, otherwise the first qualifying proposal."""
    owners: dict[str, str] = {}
    for proposal in proposals:
        if proposal.duplicate_of or PARTIAL_VERIFICATION not in proposal.qualifications:
            continue
        key = (
            proposal.verification_group_id
            or proposal.equivalent_section_digest
            or proposal.proposal_id
        )
        if proposal.disposition == "saved" or key not in owners:
            owners[key] = proposal.proposal_id
    return set(owners.values())


def _duplicate_details(proposal: Proposal, destination: str) -> list[str]:
    if proposal.reason == "already_present" and proposal.actual_paths:
        return [
            "Proposed lesson matches guidance in " + ", ".join(proposal.actual_paths),
            _confirmed_lesson(proposal, destination),
            *_verification_notes(proposal),
        ]
    if not proposal.actual_paths and proposal.duplicate_of is None:
        return [
            f"### Location unconfirmed: {markdown_text(proposal.title)}\n\n"
            + _markdown_block(proposal.markdown),
            *_verification_notes(proposal),
        ]
    return []


def _saved_lessons(
    groups: _SavedProposalGroups,
    destination: str,
    warning_owners: set[str],
) -> list[str]:
    parts = []
    mixed_operations = len({operation for _, operation in groups}) > 1
    for (paths, operation), proposals in groups.items():
        label = "Saved in "
        if mixed_operations:
            label = "Updated in " if operation == "update" else "Added to "
        parts.append(label + ", ".join(paths))
        for proposal in proposals:
            parts.append(_confirmed_lesson(proposal, destination))
            parts.extend(_verification_notes(proposal))
            if proposal.proposal_id in warning_owners:
                parts.append(PARTIAL_VERIFICATION)
            if proposal.current_location_unconfirmed:
                parts.append(
                    "This save was confirmed at the last recorded location; its current location is uncertain."
                )
    return parts


def _proposal_sections(proposals: tuple[Proposal, ...], destination: str) -> list[str]:
    warning_owners = _warning_owners(proposals)
    groups: _SavedProposalGroups = defaultdict(list)
    shown_targets: set[str] = set()
    parts = []
    for proposal in proposals:
        if proposal.disposition == "saved":
            locations = (
                proposal.actual_paths
                or proposal.last_confirmed_paths
                or (proposal.intended_path,)
            )
            groups[locations, proposal.operation].append(proposal)
            continue
        if proposal.disposition == "duplicate":
            parts.extend(_duplicate_details(proposal, destination))
        else:
            parts.append(_recovery(proposal, destination, shown_targets))
        if proposal.proposal_id in warning_owners:
            parts.append(PARTIAL_VERIFICATION)
    parts.extend(_saved_lessons(groups, destination, warning_owners))
    return parts


def render_body(outcome: LearningOutcome, for_summary: bool = False) -> str:
    """Return the report body without writing it or adding delivery wrappers.

    Summary reports escape diagnostics and rebase links to the summary path.
    Terminal reports keep diagnostics literal and resolve links from their source.
    """
    destination = outcome.summary_path if for_summary else ""
    parts = _diagnostics(outcome, for_summary)
    parts.extend(_proposal_sections(outcome.proposals, destination))
    if outcome.organization_status in {"deferred", "failed", "unconfirmed"}:
        parts.append("Memory organization: " + outcome.organization_reason)
    if outcome.index_status == "failed":
        parts.append(
            "Memory index refresh failed; confirmed Markdown saves are unchanged."
        )
    parts.extend(_delivery_notes(outcome))
    return "\n\n".join(parts)

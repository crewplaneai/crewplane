"""Resolve validated learning decisions against the whole extraction batch."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from .bullet_checks import bullet_checks_complete, has_forward_reference
from .candidates import validate_candidate_evidence
from .learning import LearningIdentity, Proposal
from .lesson_comparison import SectionRevision
from .lesson_matcher import LessonMatcher
from .lesson_rendering import render_candidate
from .markdown import SectionBudgetExceeded, parse_markdown
from .models import PARTIAL_VERIFICATION, digest_payload

if TYPE_CHECKING:
    from collections.abc import Callable, Collection

    from .candidates import CandidateDocument
    from .packets import EvidencePacket
    from .sections import MarkdownSection


def _competes(proposal: Proposal) -> bool:
    return (
        proposal.disposition == "pending"
        or proposal.reason == "execution_warning_in_guidance"
    )


def _qualify_group(group: list[Proposal], decisions: dict[str, Proposal]) -> None:
    """A shared save needs the group's warning without borrowing its authority."""
    if not any(PARTIAL_VERIFICATION in p.qualifications for p in group):
        return
    group_id = next(
        (p.verification_group_id for p in group if p.verification_group_id),
        group[0].proposal_id,
    )
    for member in group:
        primary = decisions[member.proposal_id]
        qualifications = primary.qualifications
        if primary.duplicate_of is None and PARTIAL_VERIFICATION not in qualifications:
            qualifications = (*qualifications, PARTIAL_VERIFICATION)
        decisions[member.proposal_id] = primary.model_copy(
            update={"qualifications": qualifications, "verification_group_id": group_id}
        )


def _duplicate(proposal: Proposal, primary: Proposal) -> Proposal:
    return proposal.model_copy(
        update={
            "disposition": "duplicate",
            "duplicate_of": primary.proposal_id,
            "reason": "duplicate_proposal",
        }
    )


@dataclass(frozen=True)
class ProposalBatchClassifier:
    """Resolve conflicts before allowing a replacement or a matching addition."""

    matcher: LessonMatcher

    def classify(
        self,
        proposals: tuple[Proposal, ...],
        supplied_section_ids: frozenset[str],
    ) -> tuple[Proposal, ...]:
        return self._resolve_batch(proposals, supplied_section_ids)

    def recheck_publication(
        self, proposals: tuple[Proposal, ...]
    ) -> tuple[Proposal, ...]:
        """Check additions against the intact baseline before any target is replaced."""
        return self._resolve_batch(proposals, None)

    def _resolve_batch(
        self, proposals: tuple[Proposal, ...], supplied: frozenset[str] | None
    ) -> tuple[Proposal, ...]:
        groups, decisions = self._advice_groups(proposals, supplied)
        duplicate_rule_ids: set[str] = set()
        disputed: set[str] = set()
        rules_per_target: Counter[str] = Counter()
        for group in groups:
            # A rejected reminder can disqualify a proposal without settling a dispute.
            rules_per_target.update(
                {p.target.section_id for p in group if p.target and _competes(p)}
            )
            if len(group) < 2:
                continue
            if any(p.comparison.decision == "conflict" for p in group):
                disputed.update(p.proposal_id for p in group)
            # Previously rejected replacements still compete when aliases merge groups.
            targets = {p.target.section_id for p in group if p.target}
            if len(targets) > 1:
                duplicate_rule_ids.update(p.proposal_id for p in group if p.target)
            decisions.update(self._classify_group(group))
            _qualify_group(group, decisions)
        # Newly equivalent groups can merge primaries that already had duplicates.
        for proposal in proposals:
            if proposal.duplicate_of is None:
                continue
            owner = decisions[proposal.duplicate_of]
            if owner.duplicate_of:
                decisions[proposal.proposal_id] = _duplicate(
                    proposal, decisions[owner.duplicate_of]
                )
        return self._guard_replacements(
            tuple(decisions.values()), duplicate_rule_ids, disputed, rules_per_target
        )

    def _advice_groups(
        self, proposals: tuple[Proposal, ...], supplied: frozenset[str] | None
    ) -> tuple[Collection[list[Proposal]], dict[str, Proposal]]:
        groups: dict[str, list[Proposal]] = defaultdict(list)
        decisions = {}
        for proposal in proposals:
            try:
                keys = self.matcher.proposal_keys(
                    proposal.source_path, proposal.markdown
                )
            except ValueError as error:
                keys = None
                if proposal.disposition == "pending":
                    reason = (
                        "capacity_limit"
                        if isinstance(error, SectionBudgetExceeded)
                        else "unsafe_markdown_append"
                    )
                    proposal = proposal.unsaved(reason)

            if supplied is not None and keys and keys.has_reminder:
                proposal = proposal.unsaved("execution_warning_in_guidance")
            if supplied is not None or (
                proposal.disposition == "pending"
                and proposal.operation == "add"
                and proposal.comparison.decision == "compatible"
            ):
                proposal = self._against_memory(
                    proposal, keys.advice if keys else None, supplied or frozenset()
                )
            if keys is not None:
                groups[keys.rule].append(proposal)
            decisions[proposal.proposal_id] = proposal
        return groups.values(), decisions

    def _classify_group(self, group: list[Proposal]) -> dict[str, Proposal]:
        decisions = {}
        conflicts: dict[frozenset[str], Proposal] = {}
        for proposal in group:
            if proposal.comparison.decision == "conflict" and not proposal.duplicate_of:
                targets = frozenset(proposal.comparison.section_ids)
                primary = conflicts.setdefault(targets, proposal)
                if primary is not proposal:
                    decisions[proposal.proposal_id] = _duplicate(proposal, primary)

        updates: dict[str, Proposal] = {}
        # Rejected replacements still block matching additions, but cannot
        # displace an independently eligible update to the same revision.
        for proposal in sorted(group, key=lambda p: p.disposition != "pending"):
            if proposal.target is None or proposal.disposition == "duplicate":
                continue
            target = proposal.target.section_id
            conflict = next((p for ids, p in conflicts.items() if target in ids), None)
            primary = conflict or updates.setdefault(target, proposal)
            if primary is not proposal and proposal.disposition == "pending":
                decisions[proposal.proposal_id] = _duplicate(proposal, primary)

        blocked_by = next(iter(conflicts.values()), None) or next(
            iter(updates.values()), None
        )
        decisions.update(self._classify_additions(group, blocked_by))
        return decisions

    def _classify_additions(
        self, group: list[Proposal], primary: Proposal | None
    ) -> dict[str, Proposal]:
        additions = [
            p for p in group if p.comparison.decision == "compatible" and _competes(p)
        ]
        if not additions:
            return {}
        decisions = {}
        present = next((p for p in group if p.reason == "already_present"), None)
        if primary is None and present is not None:
            for proposal in additions:
                decisions[proposal.proposal_id] = proposal.already_present(
                    present.actual_paths[0], present.equivalent_section_digest
                )
            return decisions

        primary = primary or next(
            (p for p in additions if p.disposition == "pending"), additions[0]
        )
        for proposal in additions:
            if proposal is not primary:
                decisions[proposal.proposal_id] = _duplicate(proposal, primary)
        return decisions

    @staticmethod
    def _guard_replacements(
        proposals: tuple[Proposal, ...],
        duplicate_rule_ids: Collection[str],
        disputed: Collection[str],
        rules_per_target: Counter[str],
    ) -> tuple[Proposal, ...]:
        """Also enforce the batch invariant at the writer boundary."""
        conflicts = {
            key
            for p in proposals
            if p.comparison.decision == "conflict"
            for key in p.comparison.section_ids
        }
        checked = []
        for proposal in proposals:
            if proposal.target is not None and proposal.disposition == "pending":
                key = proposal.target.section_id
                if key in conflicts or proposal.proposal_id in disputed:
                    proposal = proposal.unsaved("conflicting_replacement")
                elif rules_per_target[key] > 1:
                    proposal = proposal.unsaved("overlapping_replacement_targets")
                elif proposal.proposal_id in duplicate_rule_ids:
                    proposal = proposal.unsaved("replacement_would_duplicate_rule")
            checked.append(proposal)
        return tuple(checked)

    def _against_memory(
        self, proposal: Proposal, key: str | None, supplied: frozenset[str]
    ) -> Proposal:
        comparison = proposal.comparison
        if comparison.decision == "conflict":
            return proposal.unsaved("conflicting_current_memory")
        title_requests_check = any(
            map(has_forward_reference, parse_markdown(proposal.title))
        )
        if title_requests_check and not bullet_checks_complete(
            f"- {proposal.title}\n\n  " + proposal.markdown.removeprefix("- ")
        ):
            return proposal.unsaved("unsafe_markdown_append")

        matcher = self.matcher
        if proposal.target is not None:
            original = matcher.find_exact_revision(proposal.target)
            if original is None:
                raise ValueError("Unknown current-memory section reference.")
            matcher = replace(matcher, sections=(original,))
        matches = matcher.find_matching_key(key)
        equivalent_digest = None
        if matches:
            section = matches[0]
        elif (
            comparison.decision in {"replace", "equivalent"}
            and not set(comparison.section_ids) <= supplied
        ):
            return proposal.unsaved("comparison_target_not_supplied")
        elif comparison.decision == "equivalent":
            section = next(
                s for s in matcher.sections if s.identity == comparison.section_ids[0]
            )
            equivalent_digest = digest_payload(section.content)
        else:
            return proposal
        actual = proposal.intended_path
        if proposal.target is None:
            actual = str(Path(actual).parent / section.path)
        return proposal.already_present(actual, equivalent_digest).model_copy(
            update={"verification_group_id": section.identity}
        )


def classify_candidates(
    document: CandidateDocument,
    packet: EvidencePacket,
    sections: tuple[MarkdownSection, ...],
    target: Path,
    identity: LearningIdentity,
    resolve_alias: Callable[[str], str | None] | None = None,
    supplied_section_ids: frozenset[str] = frozenset(),
) -> tuple[Proposal, ...]:
    """Classify lessons using retained evidence and return them in document order."""
    evidence_by_id = validate_candidate_evidence(document, packet)
    nodes = {node.node_id: node.report_qualifications for node in packet.nodes}
    section_by_id = {s.identity: s for s in sections}
    proposals = []
    for index, candidate in enumerate(document.lessons):
        comparison = candidate.comparison
        if not set(comparison.section_ids) <= section_by_id.keys():
            raise ValueError("Unknown current-memory section reference.")
        if comparison.decision == "unsupported":
            continue
        if (
            comparison.decision == "replace"
            and comparison.section_ids[0] not in supplied_section_ids
        ):
            raise ValueError(
                "Replacement must target one supplied current-memory section."
            )
        replacement = (
            section_by_id[comparison.section_ids[0]]
            if comparison.decision == "replace"
            else None
        )
        destination = target.parent / replacement.path if replacement else target
        rendered = render_candidate(candidate, evidence_by_id, destination)
        proposal_id = digest_payload(
            (identity.artifact_key, identity.workflow_signature, index)
        )
        proposal = Proposal(
            proposal_id=proposal_id,
            title=candidate.title,
            markdown=rendered.markdown,
            qualifications=tuple(
                dict.fromkeys(
                    (
                        *packet.qualifications,
                        *(
                            q
                            for item in rendered.evidence
                            for q in nodes.get(item.node_id, ())
                        ),
                        *(q for item in rendered.evidence for q in item.qualifications),
                    )
                )
            ),
            evidence=rendered.evidence,
            intended_path=str(destination),
            operation="update" if replacement else "add",
            target=SectionRevision.capture(replacement) if replacement else None,
            comparison=comparison,
            conflicting_sections=tuple(
                SectionRevision.capture(section_by_id[key])
                for key in comparison.section_ids
            )
            if comparison.decision == "conflict"
            else (),
            topic=rendered.topic,
        )
        proposals.append(proposal)
    classifier = ProposalBatchClassifier(
        LessonMatcher(sections, resolve_alias, target.parent)
    )
    return classifier.classify(tuple(proposals), supplied_section_ids)

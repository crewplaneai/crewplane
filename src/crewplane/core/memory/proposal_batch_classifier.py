"""Resolve validated learning decisions against the whole extraction batch."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from .bullet_checks import bullet_checks_complete, has_forward_reference
from .candidates import assess_candidate, validate_candidate_evidence
from .learning import LearningIdentity, Proposal
from .lesson_comparison import SectionRevision
from .lesson_matcher import LessonMatcher
from .lesson_rendering import render_candidate
from .markdown import SectionBudgetExceeded, parse_markdown
from .models import PARTIAL_VERIFICATION, digest_payload

if TYPE_CHECKING:
    from collections.abc import Callable, Collection

    from .candidates import CandidateDocument, LessonProposal
    from .lesson_comparison import LessonComparison
    from .lesson_matcher import LessonKeys
    from .models import EvidenceReceipt
    from .packets import EvidencePacket
    from .sections import MarkdownSection

_EXECUTION_WARNING = "execution_warning_in_guidance"


def _competes(proposal: Proposal) -> bool:
    return proposal.disposition == "pending" or proposal.reason == _EXECUTION_WARNING


def _qualify_group(group: list[Proposal], decisions: dict[str, Proposal]) -> None:
    """A shared save needs the group's warning without borrowing its authority."""
    if not any(PARTIAL_VERIFICATION in p.qualifications for p in group):
        return
    group_id = next(
        (p.verification_group_id for p in group if p.verification_group_id),
        group[0].proposal_id,
    )
    for member in group:
        decision = decisions[member.proposal_id]
        qualifications = decision.qualifications
        if decision.duplicate_of is None and PARTIAL_VERIFICATION not in qualifications:
            qualifications = (*qualifications, PARTIAL_VERIFICATION)
        decisions[member.proposal_id] = decision.model_copy(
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
        """Check the full extraction batch and return decisions in input order.

        Without an exact match, replacement and equivalence claims require
        section IDs supplied to the extractor. Publication rechecks memory
        only for pending compatible additions before resolving the batch again.
        """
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
        duplicate_rule_proposal_ids: set[str] = set()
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
                duplicate_rule_proposal_ids.update(
                    p.proposal_id for p in group if p.target
                )
            decisions.update(_classify_group(group))
            _qualify_group(group, decisions)
        _reassign_duplicates(proposals, decisions)
        return self._guard_replacements(
            tuple(decisions.values()),
            duplicate_rule_proposal_ids,
            disputed,
            rules_per_target,
        )

    def _advice_groups(
        self, proposals: tuple[Proposal, ...], supplied: frozenset[str] | None
    ) -> tuple[Collection[list[Proposal]], dict[str, Proposal]]:
        groups: dict[str, list[Proposal]] = defaultdict(list)
        decisions = {}
        for proposal in proposals:
            proposal, keys = self._evaluate_keys(proposal)
            if supplied is not None and keys and keys.has_reminder:
                proposal = proposal.unsaved(_EXECUTION_WARNING)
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

    def _evaluate_keys(self, proposal: Proposal) -> tuple[Proposal, LessonKeys | None]:
        try:
            keys = self.matcher.proposal_keys(proposal.source_path, proposal.markdown)
        except ValueError as error:
            if proposal.disposition != "pending":
                return proposal, None
            reason = (
                "capacity_limit"
                if isinstance(error, SectionBudgetExceeded)
                else "unsafe_markdown_append"
            )
            return proposal.unsaved(reason), None
        return proposal, keys

    @staticmethod
    def _guard_replacements(
        proposals: tuple[Proposal, ...],
        duplicate_rule_proposal_ids: Collection[str],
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
                elif proposal.proposal_id in duplicate_rule_proposal_ids:
                    proposal = proposal.unsaved("replacement_would_duplicate_rule")
            checked.append(proposal)
        return tuple(checked)

    def _against_memory(
        self, proposal: Proposal, key: str | None, supplied: frozenset[str]
    ) -> Proposal:
        comparison = proposal.comparison
        if comparison.decision == "conflict":
            return proposal.unsaved("conflicting_current_memory")
        if not _title_checks_complete(proposal):
            return proposal.unsaved("unsafe_markdown_append")

        matcher = self._matcher_for(proposal)
        matches = matcher.find_matching_key(key)
        if matches:
            return _already_present(proposal, matches[0])
        if (
            comparison.decision in {"replace", "equivalent"}
            and not set(comparison.section_ids) <= supplied
        ):
            return proposal.unsaved("comparison_target_not_supplied")
        if comparison.decision != "equivalent":
            return proposal
        section = next(
            s for s in matcher.sections if s.identity == comparison.section_ids[0]
        )
        return _already_present(proposal, section, digest_payload(section.content))

    def _matcher_for(self, proposal: Proposal) -> LessonMatcher:
        if proposal.target is None:
            return self.matcher
        original = self.matcher.find_exact_revision(proposal.target)
        if original is None:
            raise ValueError("Unknown current-memory section reference.")
        return replace(self.matcher, sections=(original,))


def _title_checks_complete(proposal: Proposal) -> bool:
    if not any(map(has_forward_reference, parse_markdown(proposal.title))):
        return True
    return bullet_checks_complete(
        f"- {proposal.title}\n\n  " + proposal.markdown.removeprefix("- ")
    )


def _already_present(
    proposal: Proposal, section: MarkdownSection, equivalent_digest: str | None = None
) -> Proposal:
    actual = proposal.intended_path
    if proposal.target is None:
        actual = str(Path(actual).parent / section.path)
    return proposal.already_present(actual, equivalent_digest).model_copy(
        update={"verification_group_id": section.identity}
    )


def _classify_group(group: list[Proposal]) -> dict[str, Proposal]:
    decisions: dict[str, Proposal] = {}
    conflicts = _index_conflicts(group, decisions)
    updates = _select_replacements(group, conflicts, decisions)
    blocked_by = next(iter(conflicts.values()), None) or next(
        iter(updates.values()), None
    )
    decisions.update(_classify_additions(group, blocked_by))
    return decisions


def _index_conflicts(
    group: list[Proposal], decisions: dict[str, Proposal]
) -> dict[frozenset[str], Proposal]:
    conflicts: dict[frozenset[str], Proposal] = {}
    for proposal in group:
        if proposal.comparison.decision != "conflict" or proposal.duplicate_of:
            continue
        targets = frozenset(proposal.comparison.section_ids)
        primary = conflicts.setdefault(targets, proposal)
        if primary is not proposal:
            decisions[proposal.proposal_id] = _duplicate(proposal, primary)
    return conflicts


def _select_replacements(
    group: list[Proposal],
    conflicts: dict[frozenset[str], Proposal],
    decisions: dict[str, Proposal],
) -> dict[str, Proposal]:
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
    return updates


def _classify_additions(
    group: list[Proposal], primary: Proposal | None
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


def _reassign_duplicates(
    proposals: tuple[Proposal, ...], decisions: dict[str, Proposal]
) -> None:
    # Newly equivalent groups can merge primaries that already had duplicates.
    for proposal in proposals:
        if proposal.duplicate_of is None:
            continue
        owner = decisions[proposal.duplicate_of]
        if owner.duplicate_of:
            decisions[proposal.proposal_id] = _duplicate(
                proposal, decisions[owner.duplicate_of]
            )


def classify_candidates(
    document: CandidateDocument,
    packet: EvidencePacket,
    sections: tuple[MarkdownSection, ...],
    target: Path,
    identity: LearningIdentity,
    resolve_alias: Callable[[str], str | None] | None = None,
    supplied_section_ids: frozenset[str] = frozenset(),
    project_root: Path | None = None,
) -> tuple[Proposal, ...]:
    """Classify lessons using retained evidence and return them in document order."""
    evidence_by_id = validate_candidate_evidence(document, packet)
    builder = _ProposalBuilder(
        evidence_by_id=evidence_by_id,
        node_qualifications={
            node.node_id: node.report_qualifications for node in packet.nodes
        },
        packet_qualifications=packet.qualifications,
        section_by_id={s.identity: s for s in sections},
        supplied_section_ids=supplied_section_ids,
        target=target,
        identity=identity,
    )
    proposals = []
    for index, candidate in enumerate(document.lessons):
        proposal = builder.build(index, candidate)
        if proposal is None:
            continue
        assessment = assess_candidate(candidate, evidence_by_id, packet, project_root)
        if assessment.reason:
            proposal = proposal.unsaved(assessment.reason)
        elif assessment.source is not None:
            proposal = proposal.model_copy(update={"verification": assessment.source})
        proposals.append(proposal)
    classifier = ProposalBatchClassifier(
        LessonMatcher(sections, resolve_alias, target.parent)
    )
    return classifier.classify(tuple(proposals), supplied_section_ids)


@dataclass(frozen=True)
class _ProposalBuilder:
    """Render lessons using the validated evidence and section indexes for one batch."""

    evidence_by_id: dict[str, EvidenceReceipt]
    node_qualifications: dict[str, tuple[str, ...]]
    packet_qualifications: tuple[str, ...]
    section_by_id: dict[str, MarkdownSection]
    supplied_section_ids: frozenset[str]
    target: Path
    identity: LearningIdentity

    def build(self, index: int, candidate: LessonProposal) -> Proposal | None:
        comparison = candidate.comparison
        if not set(comparison.section_ids) <= self.section_by_id.keys():
            raise ValueError("Unknown current-memory section reference.")
        if comparison.decision == "unsupported":
            return None

        replacement = self._replacement_for(comparison)
        destination = (
            self.target.parent / replacement.path if replacement else self.target
        )
        rendered = render_candidate(candidate, self.evidence_by_id, destination)
        proposal_id = digest_payload(
            (self.identity.artifact_key, self.identity.workflow_signature, index)
        )
        return Proposal(
            proposal_id=proposal_id,
            title=candidate.title,
            markdown=rendered.markdown,
            qualifications=self._qualifications_for(rendered.evidence),
            evidence=tuple(item.binding() for item in rendered.evidence),
            basis=candidate.basis,
            required_checks=candidate.required_checks,
            intended_path=str(destination),
            operation="update" if replacement else "add",
            target=SectionRevision.capture(replacement) if replacement else None,
            comparison=comparison,
            conflicting_sections=self._conflicting_sections(comparison),
            topic=rendered.topic,
        )

    def _replacement_for(self, comparison: LessonComparison) -> MarkdownSection | None:
        if comparison.decision != "replace":
            return None
        section_id = comparison.section_ids[0]
        if section_id not in self.supplied_section_ids:
            raise ValueError(
                "Replacement must target one supplied current-memory section."
            )
        return self.section_by_id[section_id]

    def _qualifications_for(
        self, evidence: tuple[EvidenceReceipt, ...]
    ) -> tuple[str, ...]:
        node_warnings = (
            q
            for item in evidence
            for q in self.node_qualifications.get(item.node_id, ())
        )
        evidence_warnings = (q for item in evidence for q in item.qualifications)
        warnings = (*self.packet_qualifications, *node_warnings, *evidence_warnings)
        return tuple(dict.fromkeys(warnings))

    def _conflicting_sections(
        self, comparison: LessonComparison
    ) -> tuple[SectionRevision, ...]:
        if comparison.decision != "conflict":
            return ()
        return tuple(
            SectionRevision.capture(self.section_by_id[key])
            for key in comparison.section_ids
        )

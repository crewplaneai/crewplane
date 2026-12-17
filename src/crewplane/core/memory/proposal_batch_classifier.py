"""Resolve validated learning decisions against the whole extraction batch."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from .bullet_checks import bullet_checks_complete, has_forward_reference
from .learning import LearningIdentity, Proposal
from .lesson_comparison import SectionRevision
from .lesson_matcher import LessonMatcher
from .lesson_rendering import RenderedCandidate, render_candidate, requires_verification
from .markdown import SectionBudgetExceeded, parse_markdown
from .models import digest_payload

if TYPE_CHECKING:
    from collections.abc import Callable, Collection

    from .candidates import CandidateDocument
    from .packets import EvidencePacket
    from .sections import MarkdownSection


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
    renderings: dict[str, RenderedCandidate] = field(default_factory=dict)

    def classify(
        self,
        proposals: tuple[Proposal, ...],
        supplied_section_ids: frozenset[str],
    ) -> tuple[Proposal, ...]:
        return self._resolve_batch(
            tuple(self._against_memory(p, supplied_section_ids) for p in proposals)
        )

    def recheck_publication(
        self, proposals: tuple[Proposal, ...]
    ) -> tuple[Proposal, ...]:
        """Check additions against the intact baseline before any target is replaced."""
        return self._resolve_batch(
            tuple(
                self._against_memory(p, frozenset())
                if p.disposition == "pending"
                and p.operation == "add"
                and p.comparison.decision == "compatible"
                else p
                for p in proposals
            )
        )

    def _resolve_batch(self, proposals: tuple[Proposal, ...]) -> tuple[Proposal, ...]:
        decisions = {p.proposal_id: p for p in proposals}
        duplicate_rule_ids: set[str] = set()
        disputed: set[str] = set()
        groups, rejected = self._advice_groups(proposals)
        decisions.update(rejected)
        for group in groups:
            if len(group) < 2:
                continue
            if any(p.comparison.decision == "conflict" for p in group):
                disputed.update(p.proposal_id for p in group)
            # Previously rejected replacements still compete when aliases merge groups.
            targets = {p.target.section_id for p in group if p.target}
            if len(targets) > 1:
                duplicate_rule_ids.update(p.proposal_id for p in group if p.target)
            # Prefer the qualified version among otherwise interchangeable saves.
            group.sort(key=lambda p: not requires_verification(p.evidence))
            decisions.update(self._classify_group(group))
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
            tuple(decisions.values()), duplicate_rule_ids, disputed
        )

    def _advice_groups(
        self, proposals: tuple[Proposal, ...]
    ) -> tuple[list[list[Proposal]], dict[str, Proposal]]:
        keyed = []
        rejected = {}
        reminders = {}
        for proposal in proposals:
            try:
                full, unqualified = self.matcher.proposal_keys(
                    proposal.source_path, proposal.markdown
                )
            except ValueError as error:
                if proposal.disposition == "pending":
                    reason = (
                        "capacity_limit"
                        if isinstance(error, SectionBudgetExceeded)
                        else "unsafe_markdown_append"
                    )
                    rejected[proposal.proposal_id] = proposal.unsaved(reason)
                continue
            keyed.append((proposal, full))
            # Only evidence requiring verification can join the two forms, even
            # when the extractor already supplied the reminder.
            if requires_verification(proposal.evidence):
                reminders[full] = unqualified

        groups: dict[str, list[Proposal]] = defaultdict(list)
        for proposal, key in keyed:
            groups[reminders.get(key, key)].append(proposal)
        return list(groups.values()), rejected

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
        for proposal in group:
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
            p
            for p in group
            if p.comparison.decision == "compatible" and p.disposition == "pending"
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

        primary = primary or additions[0]
        if (
            primary.target is not None
            and primary.disposition == "pending"
            and requires_verification(additions[0].evidence)
            and not requires_verification(primary.evidence)
        ):
            # A compatible proposal cannot supply the replacement's authority.
            rendered = self.renderings.get(primary.proposal_id)
            if rendered is None:
                # The rendered bullet already includes the bound reference definitions.
                rendered = RenderedCandidate(
                    body=primary.markdown.removeprefix("- ").replace("\n  ", "\n"),
                    references="",
                    evidence=primary.evidence,
                    topic=primary.topic,
                )
            markdown = rendered.with_reminder()
            decisions[primary.proposal_id] = Proposal.model_validate(
                {**primary.model_dump(), "markdown": markdown}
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
    ) -> tuple[Proposal, ...]:
        """Also enforce the batch invariant at the writer boundary."""
        conflicts = {
            key
            for p in proposals
            if p.comparison.decision == "conflict"
            for key in p.comparison.section_ids
        }
        counts = Counter(
            p.target.section_id
            for p in proposals
            if p.target and p.disposition == "pending"
        )

        checked = []
        for proposal in proposals:
            if proposal.target is not None and proposal.disposition == "pending":
                key = proposal.target.section_id
                if key in conflicts or proposal.proposal_id in disputed:
                    proposal = proposal.unsaved("conflicting_replacement")
                elif counts[key] > 1:
                    proposal = proposal.unsaved("overlapping_replacement_targets")
                elif proposal.proposal_id in duplicate_rule_ids:
                    proposal = proposal.unsaved("replacement_would_duplicate_rule")
            checked.append(proposal)
        return tuple(checked)

    def _against_memory(self, proposal: Proposal, supplied: frozenset[str]) -> Proposal:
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
        matches = matcher.find_matching_advice(proposal.source_path, proposal.markdown)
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
        return proposal.already_present(actual, equivalent_digest)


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
    evidence_by_id = {item.evidence_id: item for item in packet.evidence}
    section_by_id = {s.identity: s for s in sections}
    proposals = []
    renderings = {}
    for index, candidate in enumerate(document.lessons):
        if candidate.comparison.decision == "unsupported":
            continue
        comparison = candidate.comparison
        if not set(comparison.section_ids) <= section_by_id.keys():
            raise ValueError("Unknown current-memory section reference.")
        replacement = (
            section_by_id[comparison.section_ids[0]]
            if comparison.decision == "replace"
            else None
        )
        destination = target.parent / replacement.path if replacement else target
        rendered = render_candidate(candidate, evidence_by_id, destination)
        if replacement is not None:
            comparison.replacement_evidence(replacement.identity, rendered.evidence)
        proposal_id = digest_payload(
            (identity.artifact_key, identity.workflow_signature, index)
        )
        renderings[proposal_id] = rendered
        proposals.append(
            Proposal(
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
                                for q in item.qualifications
                            ),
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
        )
    classifier = ProposalBatchClassifier(
        LessonMatcher(sections, resolve_alias, target.parent), renderings
    )
    return classifier.classify(tuple(proposals), supplied_section_ids)

"""Locate independently applied advice after a changed snapshot stops publication."""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

from crewplane.artifacts.memory.io import complete_memory_io
from crewplane.artifacts.memory.permissions import Permissions
from crewplane.artifacts.memory.snapshot import capture_snapshot
from crewplane.core.memory.models import digest_payload
from crewplane.core.memory.project import MEMORY_ROOT

if TYPE_CHECKING:
    from collections.abc import Callable

    from crewplane.artifacts.memory.permissions import Permission
    from crewplane.artifacts.memory.snapshot import SourceSnapshot
    from crewplane.core.memory.learning import LearningOutcome, Proposal
    from crewplane.core.memory.lesson_comparison import SectionRevision
    from crewplane.core.memory.sections import MarkdownSection


async def fresh_snapshot(
    baseline: SourceSnapshot, enabled: Callable[[], bool] | None
) -> SourceSnapshot:
    """Capture a new snapshot of the same checkout and memory directory.

    If supplied, call ``enabled`` before reading the project.

    Raises:
        ValueError: Learning is disabled or either identity has changed.
    """
    if enabled is not None and not await complete_memory_io(enabled):
        raise ValueError("Learning was disabled.")
    current = await complete_memory_io(partial(capture_snapshot, baseline.project_root))
    if (current.checkout, current.directory) != (baseline.checkout, baseline.directory):
        raise ValueError("Checkout or memory directory changed.")
    return current


def needs_revalidation(proposal: Proposal) -> bool:
    """Return whether an unsaved proposal needs a fresh snapshot.

    Recheck only when the source changed, replacement permission was unavailable,
    or the replacement proof or scope changed. A concurrent update can remove
    permission before the writer checks the snapshot.
    """
    return proposal.disposition == "unsaved" and proposal.reason in {
        "source_changed",
        "replacement_permission_unavailable",
        "replacement_proof_or_scope_changed",
    }


def reconcile_changed_sources(
    baseline: SourceSnapshot, current: SourceSnapshot, outcome: LearningOutcome
) -> LearningOutcome:
    """Confirm exact, link-equivalent advice already present. Stale writes stay unsaved."""
    proposals = list(outcome.proposals)
    matcher = current.lesson_matcher
    replacements = _ReplacementMatcher(baseline, current)
    for index, proposal in enumerate(proposals):
        if not needs_revalidation(proposal):
            continue
        if proposal.target is None:
            matches = matcher.find_matching_advice(
                proposal.source_path, proposal.markdown
            )
        else:
            matches = replacements.matches(proposal, proposal.target)
        if matches:
            path = current.project_root / MEMORY_ROOT / matches[0].path
            proposals[index] = proposal.already_present(str(path))
    return outcome.model_copy(
        update={"proposals": tuple(proposals)}
    ).with_duplicate_locations(matcher)


class _ReplacementMatcher:
    """Share one permission observation across eligible replacements in a batch."""

    def __init__(self, baseline: SourceSnapshot, current: SourceSnapshot) -> None:
        self.baseline = baseline
        self.current = current
        # An atomic topic rewrite can retire the old inode without changing the text.
        # Compare the original sections under the same verified aliases as current advice.
        self.historical = current.matcher_for(baseline.lesson_matcher.sections)
        self.permissions: dict[str, Permission] | None = None

    def matches(
        self, proposal: Proposal, target: SectionRevision
    ) -> tuple[MarkdownSection, ...]:
        """A recorded winner must agree with a unique match and cannot break a tie."""
        baseline = self.baseline.lesson_matcher
        current = self.current.lesson_matcher
        original = baseline.find_exact_revision(target)
        if original is None or current.find_equivalent_copies(original):
            return ()
        source = proposal.source_path
        if baseline.find_matching_advice(source, proposal.markdown):
            return ()

        winners = self._recorded_winners(target)
        if self.historical.find_matching_advice(source, proposal.markdown):
            return ()
        matches = current.find_matching_advice(source, proposal.markdown)
        if len(matches) != 1:
            return ()
        if not winners:
            return matches if matches[0].path == source else ()
        return matches if matches == winners else ()

    def _recorded_winners(self, target: SectionRevision) -> tuple[MarkdownSection, ...]:
        if self.permissions is None:
            self.permissions = Permissions.read(self.current).matching(self.current)
        replaced = digest_payload((self.baseline.snapshot_id, target.section_id))
        winners = []
        for section in self.current.lesson_matcher.sections:
            entry = self.permissions.get(section.identity)
            if entry and entry.replaced == replaced:
                winners.append(section)
        return tuple(winners)

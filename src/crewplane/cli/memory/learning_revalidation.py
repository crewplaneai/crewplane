"""Locate independently applied advice after a changed snapshot stops publication."""

from collections.abc import Callable
from dataclasses import replace
from functools import partial

from crewplane.artifacts.memory.io import complete_memory_io
from crewplane.artifacts.memory.permissions import Permissions
from crewplane.artifacts.memory.snapshot import SourceSnapshot, capture_snapshot
from crewplane.core.memory.learning import LearningOutcome, Proposal
from crewplane.core.memory.lesson_matcher import LessonMatcher
from crewplane.core.memory.models import digest_payload
from crewplane.core.memory.project import MEMORY_ROOT
from crewplane.core.memory.sections import MarkdownSection


async def fresh_snapshot(
    baseline: SourceSnapshot, enabled: Callable[[], bool] | None
) -> SourceSnapshot:
    if enabled is not None and not await complete_memory_io(enabled):
        raise ValueError("Learning was disabled.")
    current = await complete_memory_io(partial(capture_snapshot, baseline.project_root))
    if (current.checkout, current.directory) != (baseline.checkout, baseline.directory):
        raise ValueError("Checkout or memory directory changed.")
    return current


def needs_revalidation(proposal: Proposal) -> bool:
    """A concurrent update can remove permission before the writer checks the snapshot."""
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
    replacements = None
    # An atomic topic rewrite can retire the old inode without changing the text.
    # Compare the original sections under the same verified aliases as current advice.
    historical = replace(
        current.lesson_matcher, sections=baseline.lesson_matcher.sections
    )
    for index, proposal in enumerate(proposals):
        if not needs_revalidation(proposal):
            continue
        matcher = current.lesson_matcher
        target = proposal.target
        if target is None:
            matches = matcher.find_matching_advice(
                proposal.source_path, proposal.markdown
            )
        else:
            original = baseline.lesson_matcher.find_exact_revision(target)
            if original is None or matcher.find_equivalent_copies(original):
                continue
            if baseline.lesson_matcher.find_matching_advice(
                proposal.source_path, proposal.markdown
            ):
                continue
            if replacements is None:
                replacements = Permissions.read(current).matching(current)
            replaced = digest_payload((baseline.snapshot_id, target.section_id))
            matches = _replacement_matches(
                proposal,
                historical,
                matcher,
                tuple(
                    section
                    for section in matcher.sections
                    if (entry := replacements.get(section.identity))
                    and entry.replaced == replaced
                )
                or None,
            )
        if matches:
            path = current.project_root / MEMORY_ROOT / matches[0].path
            proposals[index] = proposal.already_present(str(path))
    return outcome.model_copy(
        update={"proposals": tuple(proposals)}
    ).with_duplicate_locations(current.lesson_matcher)


def _replacement_matches(
    proposal: Proposal,
    baseline: LessonMatcher,
    current: LessonMatcher,
    winner: tuple[MarkdownSection, ...] | None,
) -> tuple[MarkdownSection, ...]:
    """A recorded winner takes precedence over an unrelated matching bullet."""
    source = proposal.source_path
    if baseline.find_matching_advice(source, proposal.markdown):
        return ()
    matches = current.find_matching_advice(source, proposal.markdown)
    if len(matches) != 1:
        return ()
    if winner is not None:
        return matches if matches == winner else ()
    if matches[0].path != source:
        return ()
    return matches

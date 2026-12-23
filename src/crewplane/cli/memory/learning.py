"""Coordinate extraction, durable fallback, guarded saving and final reporting per pass."""

from __future__ import annotations

import uuid
from contextlib import AsyncExitStack
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Literal, cast

from crewplane.artifacts.memory.evidence import NoEligibleEvidence, capture_evidence
from crewplane.artifacts.memory.io import complete_memory_io
from crewplane.artifacts.memory.lesson_publication import prepare_publication
from crewplane.artifacts.memory.lesson_update import authorize_updates
from crewplane.artifacts.memory.organizer import organize_lessons
from crewplane.artifacts.memory.permission_session import report_unretired_losses
from crewplane.artifacts.memory.permissions import (
    PermissionChanged,
    PermissionObservation,
)
from crewplane.artifacts.memory.publication_locations import verify_report_locations
from crewplane.artifacts.memory.publication_recovery import finish_pending
from crewplane.artifacts.memory.receipts import extraction_attempt
from crewplane.artifacts.memory.reports import (
    RECEIPT,
    bind_attempt,
    bind_summary_path,
    summary_locator,
)
from crewplane.artifacts.memory.snapshot import SourceUnavailable
from crewplane.artifacts.memory.writer import save_lessons
from crewplane.core.config import load_config, resolve_memory_extractor
from crewplane.core.memory.learning import (
    LearningIdentity,
    LearningOutcome,
)
from crewplane.core.memory.lexical import LexicalCorpus
from crewplane.core.memory.project import MEMORY_ROOT
from crewplane.core.memory.proposal_batch_classifier import classify_candidates
from crewplane.core.memory.query import QueryContribution, build_query

from .extraction import execute_extraction
from .learning_failure import FailureCode, deliver_failure, failed_extraction
from .learning_report import emit, finalize_delivery, prepare_delivery
from .learning_revalidation import (
    fresh_snapshot,
    needs_revalidation,
    reconcile_changed_sources,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from rich.console import Console

    from crewplane.artifacts.memory.receipts import ExtractionAttempt
    from crewplane.artifacts.memory.snapshot import SourceSnapshot
    from crewplane.cli.run.completion import CompletedRun
    from crewplane.core.config import Config
    from crewplane.core.memory.packets import EvidencePacket
    from crewplane.core.memory.sections import MarkdownSection

    from .extraction import CandidateClassifier, ExtractionResult

_RELEVANT_LESSON_CHAR_LIMIT = 8000
_TOPIC_CATALOG_CHAR_LIMIT = 4096


def baseline_context(
    sections: tuple[MarkdownSection, ...], packet: EvidencePacket
) -> tuple[str, frozenset[str]]:
    """Return bounded topic and lesson context and the IDs of sections supplied in full."""
    query = build_query(
        tuple(
            QueryContribution(kind="literal", source=e.evidence_id, text=e.excerpt)
            for e in packet.evidence
        )
    )
    ranks = LexicalCorpus(sections).rank(query)
    lookup = {s.identity: s for s in sections}
    relevant = []
    supplied = set()
    separator = "\n\n"
    remaining = _RELEVANT_LESSON_CHAR_LIMIT
    for key in ranks:
        section = lookup[key]
        text = (
            f"Section ID: {section.identity}\nPath: {section.path}\n" + section.content
        )
        if len(text) <= remaining:
            relevant.append(text)
            supplied.add(key)
            remaining -= len(text) + len(separator)
    catalog = "\n".join(dict.fromkeys(s.path for s in sections))[
        :_TOPIC_CATALOG_CHAR_LIMIT
    ]
    context = (
        "Topic catalog\n"
        + catalog
        + "\n\nRelevant current lessons\n"
        + separator.join(relevant)
    )
    return context, frozenset(supplied)


async def _eligible_evidence(
    config: Config,
    parent: CompletedRun,
    outcome: LearningOutcome,
    learning_enabled: Callable[[], bool] | None,
) -> EvidencePacket | LearningOutcome:
    plan, stages, results = parent.plan, parent.stages_dir, parent.results_dir
    assert plan is not None and stages is not None and results is not None
    if blocker := parent.learning_blocker:
        return outcome.model_copy(
            update={
                "extraction_reason_code": "lifecycle_prerequisite",
                "extraction_reason": blocker,
            }
        )
    if not config.settings.memory.learn:
        return _skipped_extraction(outcome, "learning_disabled")
    if not plan.default_memory_extractor:
        return outcome
    if learning_enabled is not None and not await complete_memory_io(learning_enabled):
        return _skipped_extraction(outcome, "learning_disabled")
    try:
        return await complete_memory_io(
            partial(capture_evidence, plan, stages, results)
        )
    except NoEligibleEvidence:
        return _skipped_extraction(outcome, "no_eligible_evidence")


@dataclass(frozen=True)
class _PreparedExtraction:
    outcome: LearningOutcome
    observation: PermissionObservation
    extractor: str
    classify: CandidateClassifier
    context: str


async def _prepare_extraction(
    config: Config,
    parent: CompletedRun,
    outcome: LearningOutcome,
    packet: EvidencePacket,
    learning_enabled: Callable[[], bool] | None,
) -> _PreparedExtraction | LearningOutcome:
    plan = parent.plan
    assert plan is not None
    try:
        observation = await complete_memory_io(
            partial(PermissionObservation.capture, parent.project_root)
        )
        baseline = observation.snapshot
        target = parent.project_root / MEMORY_ROOT / baseline.root_path
        sections = baseline.lesson_matcher.sections
    except (OSError, ValueError):
        return _skipped_extraction(outcome, "baseline_unavailable")
    try:
        extractor = resolve_memory_extractor(config, plan.default_memory_extractor)
    except ValueError:
        return failed_extraction(outcome, "missing_extractor")
    if observation.matching is None:
        outcome = outcome.model_copy(update={"permission_issue": "unavailable"})
    context, supplied = baseline_context(sections, packet)
    if learning_enabled is not None and not await complete_memory_io(learning_enabled):
        return _skipped_extraction(outcome, "learning_disabled")
    classify = partial(
        classify_candidates,
        packet=packet,
        sections=sections,
        target=target,
        identity=outcome.identity,
        resolve_alias=baseline.link_target_uri,
        supplied_section_ids=supplied,
    )
    return _PreparedExtraction(outcome, observation, extractor, classify, context)


async def _extract(
    config: Config,
    parent: CompletedRun,
    outcome: LearningOutcome,
    attempt: ExtractionAttempt,
    learning_enabled: Callable[[], bool] | None,
) -> tuple[LearningOutcome, PermissionObservation | None, str | None]:
    packet = await _eligible_evidence(config, parent, outcome, learning_enabled)
    if isinstance(packet, LearningOutcome):
        return packet, None, None
    prepared = await _prepare_extraction(
        config, parent, outcome, packet, learning_enabled
    )
    if isinstance(prepared, LearningOutcome):
        return prepared, None, None

    result = await execute_extraction(
        config,
        parent,
        packet,
        attempt,
        prepared.extractor,
        prepared.classify,
        prepared.context,
    )
    observation = prepared.observation
    assert parent.results_dir is not None
    classified = _interpret_extraction_result(
        result, prepared.outcome, parent.results_dir, observation.snapshot
    )
    if classified.extraction_status == "failed":
        return classified, None, result.provider_diagnostic
    classified = classified.model_copy(update={"evidence_omissions": packet.omissions})
    authorized = authorize_updates(classified, observation.matching or {})
    return authorized, observation, None


def _interpret_extraction_result(
    result: ExtractionResult,
    outcome: LearningOutcome,
    results_dir: Path,
    baseline: SourceSnapshot,
) -> LearningOutcome:
    """Attach extraction provenance and the validated proposals to the outcome."""
    child_artifact = result.child_summary
    if child_artifact is None and result.child_key:
        child_artifact = results_dir.parent / result.child_key
    outcome = outcome.model_copy(
        update={
            "baseline_id": baseline.snapshot_id,
            "child_artifact": str(child_artifact) if child_artifact else None,
        }
    )
    if result.proposals is None:
        return failed_extraction(
            outcome, cast(FailureCode, result.reason), result.exit_code
        )
    return outcome.model_copy(
        update={
            "extraction_status": "succeeded",
            "extraction_reason_code": "completed",
            "extraction_reason": "Extraction completed",
            "proposals": result.proposals,
        }
    )


def _skipped_extraction(
    outcome: LearningOutcome,
    code: Literal["learning_disabled", "no_eligible_evidence", "baseline_unavailable"],
) -> LearningOutcome:
    reasons = {
        "learning_disabled": "because memory learning is disabled",
        "no_eligible_evidence": "because the run had no eligible evidence",
        "baseline_unavailable": "because the learning baseline was unavailable",
    }
    return outcome.model_copy(
        update={"extraction_reason_code": code, "extraction_reason": reasons[code]}
    )


async def _prepare_attempt(
    parent: CompletedRun, console: Console
) -> tuple[LearningOutcome, str] | None:
    if parent.kind == "dedupe":
        return None
    plan, stages, results = parent.plan, parent.stages_dir, parent.results_dir
    if plan is None or stages is None or results is None:
        reason = parent.learning_blocker or "the parent has no retained artifacts"
        await complete_memory_io(partial(emit, console, f"Learning skipped: {reason}."))
        return None
    identity = LearningIdentity(
        run_id=plan.run_id,
        artifact_key=plan.run_key_name,
        workflow_signature=plan.workflow_signature,
        attempt_id=uuid.uuid4().hex,
    )
    summary = parent.summary_path or stages / "logs/summary.md"
    try:
        locator = summary_locator(stages, summary)
    except (ValueError, OSError) as error:
        message = f"Learning skipped because its run summary is unavailable: {error}"
        await complete_memory_io(partial(emit, console, message))
        return None
    outcome = LearningOutcome(
        identity=identity,
        summary_path=str(summary.absolute()),
        receipt_path=str((results / RECEIPT).absolute()),
        extraction_status="skipped",
        extraction_reason_code="no_participating_node",
        extraction_reason="because the run had no participating node",
    )
    return outcome, locator


async def _begin_attempt(
    stack: AsyncExitStack, stages: Path, identity: LearningIdentity, locator: str
) -> ExtractionAttempt:
    attempt = await stack.enter_async_context(extraction_attempt(stages))
    await complete_memory_io(partial(bind_attempt, stages, identity))
    await complete_memory_io(partial(bind_summary_path, stages, locator))
    return attempt


async def learn_from_run(
    config: Config,
    parent: CompletedRun,
    console: Console,
    config_path: Path | None = None,
) -> LearningOutcome | None:
    """Attempt post-run learning without changing the recorded parent result.

    Returns:
        The learning outcome, or None if no attempt could be made.
        Failed extraction is reported to the console without publishing a report.
    """
    prepared = await _prepare_attempt(parent, console)
    if prepared is None:
        return None
    initial, locator = prepared
    stages, results = parent.stages_dir, parent.results_dir
    assert stages is not None and results is not None
    learning_enabled = (
        partial(_learning_enabled, config_path) if config_path is not None else None
    )
    async with AsyncExitStack() as stack:
        observation = None
        diagnostic = None
        try:
            attempt = await _begin_attempt(stack, stages, initial.identity, locator)
        except (FileExistsError, TimeoutError):
            message = (
                "A learning attempt already exists. Reopen it with "
                f"crewplane memory report --run {initial.identity.artifact_key}."
            )
            await complete_memory_io(partial(emit, console, message))
            return None
        except (OSError, ValueError):
            outcome = failed_extraction(initial, "attempt_unavailable")
        else:
            try:
                outcome, observation, diagnostic = await _extract(
                    config, parent, initial, attempt, learning_enabled
                )
            except (ValueError, OSError):
                outcome = failed_extraction(initial, "evidence_or_artifact_unavailable")
        if outcome.extraction_status == "failed":
            return await complete_memory_io(
                partial(deliver_failure, console, initial, outcome, diagnostic)
            )
        return await publish_learning_outcome(
            parent.project_root,
            stages,
            results,
            outcome,
            observation.snapshot if observation else None,
            console,
            learning_enabled,
            observed_losses=observation.lost_issuance_ids
            if observation
            else frozenset(),
        )


async def _prepare_proposals(
    baseline: SourceSnapshot, outcome: LearningOutcome, observed_losses: frozenset[str]
) -> tuple[LearningOutcome, frozenset[str]]:
    try:
        prepared = await complete_memory_io(
            partial(prepare_publication, baseline, outcome)
        )
        observed_losses |= prepared.lost_issuance_ids
        outcome = prepared.outcome
    except PermissionChanged:
        outcome = finish_pending(
            outcome.model_copy(update={"permission_issue": "unavailable"}),
            "unsaved",
            "permissions_unavailable",
        )
    except SourceUnavailable:
        outcome = finish_pending(outcome, "unsaved", "source_changed")
    except (OSError, ValueError):
        outcome = finish_pending(outcome, "unsaved", "publication_preparation_failed")
    return outcome, observed_losses


async def _revalidate_unsaved(
    baseline: SourceSnapshot,
    outcome: LearningOutcome,
    learning_enabled: Callable[[], bool] | None,
) -> LearningOutcome:
    if not any(needs_revalidation(p) for p in outcome.proposals):
        return outcome
    try:
        fresh = await fresh_snapshot(baseline, learning_enabled)
        if fresh.snapshot_id == baseline.snapshot_id:
            return outcome
        return await complete_memory_io(
            partial(reconcile_changed_sources, baseline, fresh, outcome)
        )
    except (OSError, ValueError):
        # Keep the writer's outcome, including proposals it could not save.
        return outcome


async def publish_learning_outcome(
    project_root: Path,
    stages: Path,
    results: Path,
    outcome: LearningOutcome,
    baseline: SourceSnapshot | None,
    console: Console,
    learning_enabled: Callable[[], bool] | None,
    observed_losses: frozenset[str] = frozenset(),
) -> LearningOutcome:
    """Prepare, apply, and finalize proposals while the caller holds the attempt lock."""
    if baseline is not None:
        outcome, observed_losses = await _prepare_proposals(
            baseline, outcome, observed_losses
        )
    outcome = await complete_memory_io(
        partial(prepare_delivery, stages, results, outcome, console)
    )
    if outcome.receipt_delivery != "prepared" or outcome.summary_delivery != "prepared":
        outcome = report_unretired_losses(outcome, observed_losses)
        outcome = finish_pending(outcome, "unsaved", "report_persistence_failed")
    elif baseline is not None:
        # A stale batch cannot write Markdown, but still needs locked retirement.
        outcome = await save_lessons(
            baseline, outcome, results, learning_enabled, observed_losses
        )
        outcome = await _revalidate_unsaved(baseline, outcome, learning_enabled)
    if (
        outcome.permission_issue is None
        and not outcome.permission_retirement_failed
        and any(p.disposition == "saved" for p in outcome.proposals)
    ):
        outcome = await organize_lessons(
            project_root, results, outcome, learning_enabled
        )
    elif baseline is not None:
        outcome = await complete_memory_io(
            partial(verify_report_locations, baseline.project_root, outcome, baseline)
        )
    return await complete_memory_io(
        partial(finalize_delivery, stages, results, outcome, console)
    )


def _learning_enabled(config_path: Path) -> bool:
    return load_config(config_path).settings.memory.learn

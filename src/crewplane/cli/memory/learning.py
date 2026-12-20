"""Coordinate extraction, durable fallback, guarded saving and final reporting per pass."""

import uuid
from collections.abc import Callable
from contextlib import AsyncExitStack
from functools import partial
from pathlib import Path

from rich.console import Console

from crewplane.artifacts.memory.evidence import NoEligibleEvidence, capture_evidence
from crewplane.artifacts.memory.io import complete_memory_io
from crewplane.artifacts.memory.lesson_publication import prepare_publication
from crewplane.artifacts.memory.lesson_update import authorize_updates
from crewplane.artifacts.memory.permission_session import report_unretired_losses
from crewplane.artifacts.memory.permissions import (
    PermissionChanged,
    PermissionObservation,
)
from crewplane.artifacts.memory.publication_locations import verify_report_locations
from crewplane.artifacts.memory.publication_recovery import finish_pending
from crewplane.artifacts.memory.receipts import ExtractionAttempt, extraction_attempt
from crewplane.artifacts.memory.reports import (
    RECEIPT,
    bind_attempt,
    bind_summary_path,
    summary_locator,
)
from crewplane.artifacts.memory.snapshot import SourceSnapshot, SourceUnavailable
from crewplane.artifacts.memory.writer import save_lessons
from crewplane.cli.run.completion import CompletedRun
from crewplane.core.config import Config, load_config, resolve_memory_extractor
from crewplane.core.memory.learning import (
    LearningIdentity,
    LearningOutcome,
)
from crewplane.core.memory.lexical import LexicalCorpus
from crewplane.core.memory.packets import EvidencePacket
from crewplane.core.memory.project import MEMORY_ROOT
from crewplane.core.memory.proposal_batch_classifier import classify_candidates
from crewplane.core.memory.query import QueryContribution, build_query
from crewplane.core.memory.sections import MarkdownSection

from .extraction import ExtractionResult, execute_extraction
from .learning_rendering import render_body
from .learning_report import (
    emit,
    emit_provider_diagnostic,
    finalize_delivery,
    prepare_delivery,
)
from .learning_revalidation import (
    fresh_snapshot,
    needs_revalidation,
    reconcile_changed_sources,
)

_RELEVANT_LESSON_CHAR_LIMIT = 8000
_TOPIC_CATALOG_CHAR_LIMIT = 4096


def baseline_context(
    sections: tuple[MarkdownSection, ...], packet: EvidencePacket
) -> tuple[str, frozenset[str]]:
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
    remaining = _RELEVANT_LESSON_CHAR_LIMIT
    for key in ranks:
        section = lookup[key]
        text = (
            f"Section ID: {section.identity}\nPath: {section.path}\n" + section.content
        )
        if len(text) <= remaining:
            relevant.append(text)
            supplied.add(key)
            remaining -= len(text) + 2
    catalog = "\n".join(dict.fromkeys(s.path for s in sections))[
        :_TOPIC_CATALOG_CHAR_LIMIT
    ]
    context = (
        "Topic catalog\n"
        + catalog
        + "\n\nRelevant current lessons\n"
        + "\n\n".join(relevant)
    )
    return context, frozenset(supplied)


async def _extract(
    config: Config,
    parent: CompletedRun,
    outcome: LearningOutcome,
    attempt: ExtractionAttempt,
    learning_enabled: Callable[[], bool] | None,
    console: Console,
) -> tuple[LearningOutcome, PermissionObservation | None]:
    plan, stages, results = parent.plan, parent.stages_dir, parent.results_dir
    assert plan is not None and stages is not None and results is not None
    if parent.learning_blocker:
        return outcome.model_copy(
            update={
                "extraction_reason_code": "lifecycle_prerequisite",
                "extraction_reason": parent.learning_blocker,
            }
        ), None
    if not config.settings.memory.learn:
        return _disabled_extraction(outcome), None
    if not plan.default_memory_extractor:
        return outcome, None
    if learning_enabled is not None and not await complete_memory_io(learning_enabled):
        return _disabled_extraction(outcome), None
    try:
        packet = await complete_memory_io(
            partial(capture_evidence, plan, stages, results)
        )
    except NoEligibleEvidence:
        return outcome.model_copy(
            update={
                "extraction_reason_code": "no_eligible_evidence",
                "extraction_reason": "because the run had no eligible evidence",
            }
        ), None
    try:
        observation = await complete_memory_io(
            partial(PermissionObservation.capture, parent.project_root)
        )
        baseline = observation.snapshot
        target = parent.project_root / MEMORY_ROOT / baseline.root_path
        sections = baseline.lesson_matcher.sections
    except (OSError, ValueError):
        return outcome.model_copy(
            update={
                "extraction_reason_code": "baseline_unavailable",
                "extraction_reason": "because the learning baseline was unavailable",
            }
        ), None
    try:
        extractor = resolve_memory_extractor(config, plan.default_memory_extractor)
    except ValueError:
        return _failed_extraction(outcome, "missing_extractor"), None
    if observation.matching is None:
        outcome = outcome.model_copy(update={"permission_issue": "unavailable"})
    context, supplied = baseline_context(sections, packet)
    if learning_enabled is not None and not await complete_memory_io(learning_enabled):
        return _disabled_extraction(outcome), None
    classify = partial(
        classify_candidates,
        packet=packet,
        sections=sections,
        target=target,
        identity=outcome.identity,
        resolve_alias=baseline.link_target_uri,
        supplied_section_ids=supplied,
    )
    result = await execute_extraction(
        config, parent, packet, attempt, extractor, classify, context
    )
    classified = _interpret_extraction_result(result, outcome, results, baseline)
    if classified.extraction_status == "failed":
        emit_provider_diagnostic(console, result.provider_diagnostic)
        return classified, None
    classified = classified.model_copy(update={"evidence_omissions": packet.omissions})
    return authorize_updates(classified, observation.matching or {}), observation


def _interpret_extraction_result(
    result: ExtractionResult,
    outcome: LearningOutcome,
    results: Path,
    baseline: SourceSnapshot,
) -> LearningOutcome:
    """Attach extraction provenance and the validated proposals to the outcome."""
    child_artifact = result.child_summary
    if child_artifact is None and result.child_key:
        child_artifact = results.parent / result.child_key
    outcome = outcome.model_copy(
        update={
            "baseline_id": baseline.snapshot_id,
            "child_artifact": str(child_artifact) if child_artifact else None,
        }
    )
    if result.proposals is None:
        return _failed_extraction(outcome, result.reason, result.exit_code)
    return outcome.model_copy(
        update={
            "extraction_status": "succeeded",
            "extraction_reason_code": "completed",
            "extraction_reason": "Extraction completed",
            "proposals": result.proposals,
        }
    )


def _failed_extraction(
    outcome: LearningOutcome, reason: str, exit_code: int | None = None
) -> LearningOutcome:
    details = {
        "attempt_unavailable": "The learning attempt could not be locked or recorded",
        "evidence_or_artifact_unavailable": "A required retained artifact could not be verified",
        "missing_extractor": "The selected extractor is unavailable",
        "invalid_output": "The candidate document, size, or evidence reference is invalid",
        "extractor_timeout": "The extractor timed out",
        "provider_failure": (
            f"Exit code {exit_code}"
            if exit_code is not None
            else "The extractor provider failed"
        ),
    }
    return outcome.model_copy(
        update={
            "extraction_status": "failed",
            "extraction_reason_code": reason,
            "extraction_reason": details[reason],
        }
    )


def _disabled_extraction(outcome: LearningOutcome) -> LearningOutcome:
    return outcome.model_copy(
        update={
            "extraction_reason_code": "learning_disabled",
            "extraction_reason": "because memory learning is disabled",
        }
    )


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
    if parent.kind == "dedupe":
        return None
    plan, stages, results = parent.plan, parent.stages_dir, parent.results_dir
    if plan is None or stages is None or results is None:
        emit(
            console,
            f"Learning skipped: {parent.learning_blocker or 'the parent has no retained artifacts'}.",
        )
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
        emit(
            console, f"Learning skipped because its run summary is unavailable: {error}"
        )
        return None
    outcome = LearningOutcome(
        identity=identity,
        summary_path=str(summary.absolute()),
        receipt_path=str((results / RECEIPT).absolute()),
        extraction_status="skipped",
        extraction_reason_code="no_participating_node",
        extraction_reason="because the run had no participating node",
    )
    learning_enabled = (
        partial(_learning_enabled, config_path) if config_path is not None else None
    )
    async with AsyncExitStack() as stack:
        observation = None
        try:
            attempt = await stack.enter_async_context(extraction_attempt(stages))
            await complete_memory_io(partial(bind_attempt, stages, identity))
            await complete_memory_io(partial(bind_summary_path, stages, locator))
        except (FileExistsError, TimeoutError):
            emit(
                console,
                f"A learning attempt already exists. Reopen it with crewplane memory report --run {identity.artifact_key}.",
            )
            return None
        except (OSError, ValueError):
            outcome = _failed_extraction(outcome, "attempt_unavailable")
        else:
            try:
                outcome, observation = await _extract(
                    config, parent, outcome, attempt, learning_enabled, console
                )
            except (ValueError, OSError):
                outcome = _failed_extraction(
                    outcome, "evidence_or_artifact_unavailable"
                )
        if outcome.extraction_status == "failed":
            delivered = emit(console, render_body(outcome))
            return outcome.model_copy(
                update={"terminal_delivery": "emitted" if delivered else "failed"}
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
            outcome = finish_pending(
                outcome, "unsaved", "publication_preparation_failed"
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
        if any(needs_revalidation(p) for p in outcome.proposals):
            try:
                fresh = await fresh_snapshot(baseline, learning_enabled)
                if fresh.snapshot_id != baseline.snapshot_id:
                    outcome = await complete_memory_io(
                        partial(reconcile_changed_sources, baseline, fresh, outcome)
                    )
            except (OSError, ValueError):
                # The prepared report already identifies these proposals as unsaved.
                pass
    if (
        outcome.permission_issue is None
        and not outcome.permission_retirement_failed
        and any(p.disposition == "saved" for p in outcome.proposals)
    ):
        from crewplane.artifacts.memory.organizer import organize_lessons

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

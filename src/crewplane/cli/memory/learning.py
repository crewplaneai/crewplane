"""Coordinate extraction, durable fallback, guarded saving and final reporting per pass."""

import uuid
from collections.abc import Callable
from contextlib import AsyncExitStack
from functools import partial
from pathlib import Path

from rich.console import Console

from crewplane.artifacts.memory.evidence import NoEligibleEvidence, capture_evidence
from crewplane.artifacts.memory.io import complete_memory_io
from crewplane.artifacts.memory.publication_locations import verify_duplicate_locations
from crewplane.artifacts.memory.publication_recovery import finish_pending
from crewplane.artifacts.memory.receipts import ExtractionAttempt, extraction_attempt
from crewplane.artifacts.memory.reports import (
    RECEIPT,
    bind_attempt,
    bind_summary_path,
    summary_locator,
)
from crewplane.artifacts.memory.snapshot import SourceSnapshot, capture_snapshot
from crewplane.artifacts.memory.writer import save_lessons
from crewplane.cli.run.completion import CompletedRun
from crewplane.core.config import Config, load_config, resolve_memory_extractor
from crewplane.core.memory.learning import (
    LearningIdentity,
    LearningOutcome,
    classify_candidates,
)
from crewplane.core.memory.lexical import LexicalCorpus
from crewplane.core.memory.packets import EvidencePacket
from crewplane.core.memory.project import MEMORY_ROOT
from crewplane.core.memory.query import QueryContribution, build_query
from crewplane.core.memory.sections import (
    MarkdownSection,
    SectionBudget,
    section_markdown,
)

from .extraction import ExtractionResult, execute_extraction
from .learning_report import emit, finalize_delivery, prepare_delivery

_RELEVANT_LESSON_CHAR_LIMIT = 8000
_TOPIC_CATALOG_CHAR_LIMIT = 4096


def _baseline_context(
    sections: tuple[MarkdownSection, ...], packet: EvidencePacket
) -> str:
    query = build_query(
        tuple(
            QueryContribution(kind="literal", source=e.evidence_id, text=e.excerpt)
            for e in packet.evidence
        )
    )
    ranks = LexicalCorpus(sections).rank(query)
    lookup = {s.identity: s for s in sections}
    relevant = []
    remaining = _RELEVANT_LESSON_CHAR_LIMIT
    for key in ranks:
        section = lookup[key]
        text = section.path + "\n" + section.content
        if len(text) <= remaining:
            relevant.append(text)
            remaining -= len(text) + 2
    catalog = "\n".join(
        dict.fromkeys(f"{s.path} — {' / '.join(s.headings)}" for s in sections)
    )[:_TOPIC_CATALOG_CHAR_LIMIT]
    return (
        "Topic catalog\n"
        + catalog
        + "\n\nRelevant current lessons\n"
        + "\n\n".join(relevant)
    )


async def _extract(
    config: Config,
    parent: CompletedRun,
    outcome: LearningOutcome,
    attempt: ExtractionAttempt,
    learning_enabled: Callable[[], bool] | None,
) -> tuple[LearningOutcome, SourceSnapshot | None]:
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
        baseline = await complete_memory_io(
            partial(capture_snapshot, parent.project_root)
        )
        target = parent.project_root / MEMORY_ROOT / baseline.root_path
        budget = SectionBudget()
        sections = tuple(
            s for f in baseline.files for s in section_markdown(f.path, f.data, budget)
        )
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
        return outcome.model_copy(
            update={
                "extraction_status": "failed",
                "extraction_reason_code": "missing_extractor",
                "extraction_reason": "the selected extractor is unavailable",
            }
        ), baseline
    context = _baseline_context(sections, packet)
    if learning_enabled is not None and not await complete_memory_io(learning_enabled):
        return _disabled_extraction(outcome), None
    result = await execute_extraction(
        config, parent, packet, attempt, extractor, context
    )
    return _interpret_extraction_result(
        result, outcome, results, baseline, packet, sections, target
    ), baseline


def _interpret_extraction_result(
    result: ExtractionResult,
    outcome: LearningOutcome,
    results: Path,
    baseline: SourceSnapshot,
    packet: EvidencePacket,
    sections: tuple[MarkdownSection, ...],
    target: Path,
) -> LearningOutcome:
    """Attach extraction provenance and classify the returned candidates."""
    outcome = outcome.model_copy(
        update={
            "baseline_id": baseline.snapshot_id,
            "child_artifact": str(results.parent / result.child_key)
            if result.child_key
            else None,
        }
    )
    if result.document is not None:
        try:
            proposals = classify_candidates(
                result.document,
                packet,
                sections,
                target,
                outcome.identity,
                baseline.root_aliases,
            )
        except ValueError:
            reason = "invalid_output"
        else:
            return outcome.model_copy(
                update={
                    "extraction_status": "succeeded",
                    "extraction_reason_code": "completed",
                    "extraction_reason": "Extraction completed",
                    "proposals": proposals,
                }
            )
    else:
        reason = result.reason
    reasons = {
        "invalid_output": "the candidate document, size, or evidence reference is invalid",
        "extractor_timeout": "the extractor timed out",
        "provider_failure": "the extractor provider failed",
    }
    return outcome.model_copy(
        update={
            "extraction_status": "failed",
            "extraction_reason_code": reason,
            "extraction_reason": reasons[reason],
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
        The learning outcome, including skipped or failed extraction and the
        report delivery statuses. A returned outcome does not guarantee
        delivery. None means this invocation did not finalize a report.
    """
    if parent.kind == "dedupe":
        return None
    plan, stages, results = parent.plan, parent.stages_dir, parent.results_dir
    if plan is None or stages is None or results is None:
        emit(
            console,
            f"Learning skipped: {parent.learning_blocker or 'the parent has no retained artifacts'}. 0 new proposals await review.",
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
            failed = outcome.model_copy(
                update={
                    "extraction_status": "failed",
                    "extraction_reason_code": "attempt_unavailable",
                    "extraction_reason": "the learning attempt could not be locked or recorded",
                }
            )
            prepared = await complete_memory_io(
                partial(prepare_delivery, stages, results, failed, console)
            )
            return await complete_memory_io(
                partial(finalize_delivery, stages, results, prepared, console)
            )
        try:
            outcome, baseline = await _extract(
                config, parent, outcome, attempt, learning_enabled
            )
        except (ValueError, OSError):
            outcome = outcome.model_copy(
                update={
                    "extraction_status": "failed",
                    "extraction_reason_code": "evidence_or_artifact_unavailable",
                    "extraction_reason": "a required retained artifact could not be verified",
                }
            )
            baseline = None
        return await _publish_learning_outcome(
            parent.project_root,
            stages,
            results,
            outcome,
            baseline,
            console,
            learning_enabled,
        )


async def _publish_learning_outcome(
    project_root: Path,
    stages: Path,
    results: Path,
    outcome: LearningOutcome,
    baseline: SourceSnapshot | None,
    console: Console,
    learning_enabled: Callable[[], bool] | None,
) -> LearningOutcome:
    """Prepare, apply, and finalize proposals while the caller holds the attempt lock."""
    outcome = await complete_memory_io(
        partial(prepare_delivery, stages, results, outcome, console)
    )
    if outcome.receipt_delivery != "prepared" or outcome.summary_delivery != "prepared":
        outcome = finish_pending(outcome, "unsaved", "report_persistence_failed")
    elif baseline is not None:
        outcome = await save_lessons(baseline, outcome, results, learning_enabled)
    if any(p.disposition == "saved" for p in outcome.proposals):
        from crewplane.artifacts.memory.organizer import organize_lessons

        outcome = await organize_lessons(
            project_root, results, outcome, learning_enabled
        )
    elif baseline is not None:
        outcome = await complete_memory_io(
            partial(
                verify_duplicate_locations, baseline.project_root, outcome, baseline
            )
        )
    return await complete_memory_io(
        partial(finalize_delivery, stages, results, outcome, console)
    )


def _learning_enabled(config_path: Path) -> bool:
    return load_config(config_path).settings.memory.learn

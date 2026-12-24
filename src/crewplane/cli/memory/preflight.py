"""Prepare one current Markdown generation and freeze selections before execution."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import NamedTuple

from crewplane.artifacts.memory.asset_installation import use_prepared_assets
from crewplane.artifacts.memory.index import (
    keyword_rankings,
    prepare_memory,
    reusable_vectors,
    store_vectors,
)
from crewplane.artifacts.memory.io import complete_memory_io
from crewplane.artifacts.memory.scoring_assets import PreparedAssets
from crewplane.artifacts.memory.selections import (
    frozen_memory_selections,
    memory_execution_plan_size,
)
from crewplane.artifacts.memory.snapshot import capture_snapshot
from crewplane.cli.run.context import preview_execution_plan
from crewplane.core.config import Config, MemorySettings
from crewplane.core.memory.models import digest_payload
from crewplane.core.memory.policy import (
    SCORING_TIMEOUT_SECONDS,
    remaining_compilation_time,
    within_compilation_deadline,
)
from crewplane.core.memory.query import QueryContribution, build_query
from crewplane.core.memory.recall import empty_selections
from crewplane.core.memory.retrieval import (
    RoleRetrieval,
    fuse_candidates,
    select_lexical_sections,
    select_sections,
)
from crewplane.core.memory.scoring import (
    DenseRequest,
    NumericalIdentity,
    RerankPair,
    ScoringText,
    TokenOmission,
)
from crewplane.core.memory.sections import PreparedMemory
from crewplane.core.memory.selection import CandidateRank, MemorySelection
from crewplane.core.preflight.compile_state import PreflightCompileOptions
from crewplane.core.preflight.compiler import (
    capture_preflight,
    failed_capture,
    finalize_preflight,
)
from crewplane.core.preflight.diagnostics import (
    PreflightDiagnostic,
    PreflightDiagnosticCode,
    PreflightDiagnosticPhase,
)
from crewplane.core.preflight.models import PreflightCompilationPreview
from crewplane.core.preflight.runtime_config import RuntimeConfigSnapshot
from crewplane.core.preflight.source import PreflightWorkflowSource
from crewplane.core.preflight.staging import CapturedCompilation
from crewplane.runtime.agent.process.drain import unconfirmed_process_cleanup

from .scoring import build_rerank_request, score_dense, score_rerank

RERANK_CANDIDATE_LIMIT = 20
_SECTION_ENCODER_INPUT_LIMIT = 8192
_DENSE_SECTION_CANDIDATE_LIMIT = 30
_MAX_LEXICAL_RESERVE_SECONDS = 30.0


class _DenseExchange(NamedTuple):
    request: DenseRequest
    sections_by_input: dict[str, list[str]]
    texts: dict[str, str]
    input_by_section: dict[str, str]


class _NumericalSelection(NamedTuple):
    ranks: tuple[CandidateRank, ...]
    admitted: tuple[str, ...]
    identity: NumericalIdentity
    detail: str


def prepare_project(
    root: Path, writable: bool, deadline: float | None = None
) -> PreparedMemory:
    """Capture one Markdown generation and refresh its cache only if writable."""
    return prepare_memory(capture_snapshot(root, deadline), writable, deadline)


async def compile_memory_preflight(
    source: PreflightWorkflowSource,
    config: Config,
    runtime_snapshot: RuntimeConfigSnapshot,
    options: PreflightCompileOptions,
) -> PreflightCompilationPreview:
    """Capture once, resolve one batch and finalize before parent history lookup."""
    if source.uses_memory:
        deadline = time.monotonic() + SCORING_TIMEOUT_SECONDS
        try:
            view = await complete_memory_io(
                partial(
                    prepare_project,
                    options.project_root,
                    options.memory_cache_writable,
                    deadline,
                )
            )
            remaining_compilation_time(deadline)
            options = replace(options, memory_deadline=deadline, memory_snapshot=view)
        except (ValueError, OSError) as error:
            options = _memory_unavailable(options, error)

    try:
        captured = await complete_memory_io(
            partial(capture_preflight, source, config, runtime_snapshot, options)
        )
    except TimeoutError as error:
        if (
            options.memory_deadline is None
            or unconfirmed_process_cleanup(error) is not None
        ):
            raise
        options = _memory_unavailable(options, error)
        captured = await complete_memory_io(
            partial(capture_preflight, source, config, runtime_snapshot, options)
        )
    if isinstance(captured, PreflightCompilationPreview):
        return captured
    if not captured.memory_roles:
        return await complete_memory_io(partial(_finalize, captured, (), True))
    from .recall import resolve_recall

    resolved = await resolve_recall(captured)
    if isinstance(resolved, PreflightCompilationPreview):
        return resolved
    if resolved is None:
        return await complete_memory_io(
            partial(_finalize, captured, empty_selections(captured.memory_roles), False)
        )
    return await complete_memory_io(partial(_finalize, captured, resolved, True))


def _memory_unavailable(
    options: PreflightCompileOptions, error: ValueError | OSError
) -> PreflightCompileOptions:
    reason = f"Project memory unavailable: {error}"
    diagnostic = PreflightDiagnostic(
        code=PreflightDiagnosticCode.PREFLIGHT_VALIDATION,
        phase=PreflightDiagnosticPhase.VALIDATION,
        severity="warning",
        message=reason,
    )
    return replace(
        options,
        memory_deadline=None,
        memory_snapshot=PreparedMemory(
            digest_payload(("unavailable", reason)),
            (),
            diagnostic=reason,
            status="unavailable",
        ),
        additional_diagnostics=(*options.additional_diagnostics, diagnostic),
    )


def _finalize(
    captured: CapturedCompilation,
    selections: tuple[MemorySelection, ...],
    completed: bool,
) -> PreflightCompilationPreview:
    def validate_size(
        preview: PreflightCompilationPreview, deadline: float | None
    ) -> None:
        options = captured.options
        if not preview.has_errors() and frozen_memory_selections(preview):
            memory_execution_plan_size(
                preview_execution_plan(
                    preview, options.project_root, options.state_dir
                ),
                deadline=deadline,
            )

    try:
        return finalize_preflight(captured, selections, completed, validate_size)
    except ValueError as error:
        return failed_capture(captured, str(error))


async def search_memory(
    root: Path, query: str, settings: MemorySettings
) -> MemorySelection:
    """Inspect recall for a literal query, refreshing the project cache if needed."""
    deadline = time.monotonic() + SCORING_TIMEOUT_SECONDS
    view = await complete_memory_io(partial(prepare_project, root, True, deadline))
    role = RoleRetrieval(
        view,
        "inspection",
        "executor",
        build_query((QueryContribution(kind="literal", source="search", text=query),)),
        settings.max_records,
        settings.max_chars,
    )
    return (await score_roles((role,), root, True, deadline))[0]


async def score_roles(
    roles: tuple[RoleRetrieval, ...],
    project: Path,
    writable: bool,
    compilation_deadline: float | None = None,
    evaluate_numerical: bool = False,
) -> tuple[MemorySelection, ...]:
    """Select lexical recall by default. Numerical scoring is for release evaluation."""
    deadline = (
        compilation_deadline
        if compilation_deadline is not None
        else time.monotonic() + SCORING_TIMEOUT_SECONDS
    )

    def query_key(role: RoleRetrieval) -> str:
        return digest_payload(
            (
                role.query.text,
                role.query.terms,
                role.query.identifiers,
                role.query.identifier_only_terms,
            )
        )

    unique = {
        query_key(role): role
        for role in within_compilation_deadline(roles, compilation_deadline)
        if role.eligible
    }
    if not unique:
        return tuple(
            select_sections(role)
            for role in within_compilation_deadline(roles, compilation_deadline)
        )
    view, rankings = keyword_rankings(
        project,
        roles[0].corpus,
        {key: role.query for key, role in unique.items()},
        deadline,
    )
    numerical = (
        {
            key: replace(role, corpus=view)
            for key, role in unique.items()
            if role.query.task_terms
        }
        if evaluate_numerical
        else {}
    )
    result, reason = (
        await _supervise_numerical(project, numerical, rankings, writable, deadline)
        if numerical
        else ({}, "")
    )
    selections = []
    for role in within_compilation_deadline(roles, compilation_deadline):
        current = replace(role, corpus=view)
        if not role.eligible:
            selection = select_sections(current)
        elif query_key(role) in result:
            scored = result[query_key(role)]
            selection = select_sections(
                current,
                scored.ranks,
                scored.admitted,
                "hybrid_reranked",
                scored.identity,
                scored.detail,
            )
        else:
            selection = select_lexical_sections(
                current,
                rankings[query_key(role)],
                reason if current.query.task_terms else "",
            )
        selections.append(selection)
    return tuple(selections)


async def _supervise_numerical(
    project: Path,
    roles: dict[str, RoleRetrieval],
    lexical: dict[str, tuple[str, ...]],
    writable: bool,
    deadline: float,
) -> tuple[dict[str, _NumericalSelection], str]:
    result: dict[str, _NumericalSelection] = {}
    reason = ""
    try:
        remaining = remaining_compilation_time(deadline)
        # Leave time to pack lexical results and freeze the plan after scorer cleanup.
        reserve = min(_MAX_LEXICAL_RESERVE_SECONDS, remaining / 2)
        scoring_deadline = deadline - reserve
        async with (
            asyncio.timeout(remaining - reserve),
            use_prepared_assets(project, scoring_deadline) as assets,
        ):
            result = await _numerical(
                project, roles, lexical, assets, writable, scoring_deadline
            )
    except (ValueError, OSError, RuntimeError, TimeoutError) as error:
        if unconfirmed_process_cleanup(error) is not None:
            raise
        reason = "Semantic scorer unavailable. Used lexical retrieval."
    return result, reason


def _prepare_dense_exchange(
    project: Path,
    view: PreparedMemory,
    roles: dict[str, RoleRetrieval],
    identity: NumericalIdentity,
    deadline: float,
) -> _DenseExchange:
    texts: dict[str, str] = {}
    by_input: dict[str, list[str]] = {}
    section_inputs: dict[str, str] = {}
    for section in within_compilation_deadline(view.sections, deadline):
        text = section.encoder_text
        input_id = digest_payload(text)
        section_id = section.identity
        texts[input_id] = text
        by_input.setdefault(input_id, []).append(section_id)
        section_inputs[section_id] = input_id
    if len(texts) > _SECTION_ENCODER_INPUT_LIMIT:
        raise ValueError("Section encoder exchange exceeds its memory budget.")
    cached = reusable_vectors(
        project, view.snapshot_id, digest_payload(identity.model_dump())
    )
    queries = tuple(
        ScoringText(input_id=key, text=role.query.text) for key, role in roles.items()
    )
    request = DenseRequest(
        identity=identity,
        facets=queries,
        return_vectors=True,
        windows=tuple(
            ScoringText(input_id=key, text=text)
            for key, text in texts.items()
            if key not in cached
        ),
        reuse=tuple(cached[key] for key in texts if key in cached),
    )
    return _DenseExchange(request, by_input, texts, section_inputs)


async def _numerical(
    project: Path,
    roles: dict[str, RoleRetrieval],
    lexical: dict[str, tuple[str, ...]],
    assets: PreparedAssets,
    writable: bool,
    deadline: float,
) -> dict[str, _NumericalSelection]:
    view = next(iter(roles.values())).corpus
    exchange = _prepare_dense_exchange(project, view, roles, assets.identity, deadline)
    request = exchange.request
    dense = await score_dense(request, assets, remaining_compilation_time(deadline))
    dense.validate_request(request)
    detail = (
        "Incomplete semantic coverage."
        if dense.window_omissions or dense.facet_omissions
        else ""
    )
    if (
        writable
        and dense.encoded
        and not store_vectors(project, view.snapshot_id, dense.encoded)
    ):
        detail += " Vector cache update deferred."
    dense_ranks = {
        r.facet_id: tuple(
            key
            for hit in r.candidates
            for key in exchange.sections_by_input[hit.window_id]
        )[:_DENSE_SECTION_CANDIDATE_LIMIT]
        for r in dense.rankings
    }
    ranks = {
        key: fuse_candidates(role, lexical[key], dense_ranks.get(key, ()))
        for key, role in roles.items()
    }
    pairs = (
        RerankPair(
            pair_id=digest_payload((key, r.section_id)),
            role_id=key,
            facet_id=key,
            window_id=r.section_id,
            query=roles[key].query.text,
            passage=exchange.texts[exchange.input_by_section[r.section_id]],
        )
        for key, ranked in ranks.items()
        for r in ranked[:RERANK_CANDIDATE_LIMIT]
    )
    rerank = build_rerank_request(pairs, assets, deadline)
    scores = {}
    omissions: dict[tuple[str, str], TokenOmission] = {}
    if rerank.pairs:
        reranked = await score_rerank(
            rerank, assets, remaining_compilation_time(deadline)
        )
        reranked.validate_request(rerank)
        scores = {score.pair_id: score.score for score in reranked.scores}
        by_pair = {omission.input_id: omission for omission in reranked.omissions}
        omissions = {
            (pair.role_id, pair.window_id): by_pair[pair.pair_id]
            for pair in rerank.pairs
            if pair.pair_id in by_pair
        }
    return {
        key: _assemble_rerank_outcome(
            key, ranked, scores, omissions, assets.identity, detail
        )
        for key, ranked in ranks.items()
    }


def _assemble_rerank_outcome(
    key: str,
    ranked: tuple[CandidateRank, ...],
    scores: dict[str, float],
    omissions: dict[tuple[str, str], TokenOmission],
    identity: NumericalIdentity,
    detail: str,
) -> _NumericalSelection:
    attempted = ranked[:RERANK_CANDIDATE_LIMIT]
    annotated = tuple(
        rank.model_copy(update={"rerank_omission": omission})
        if (omission := omissions.get((key, rank.section_id))) is not None
        else rank
        for rank in attempted
    ) + tuple(
        rank.model_copy(update={"rerank_cap_excluded": True})
        for rank in ranked[RERANK_CANDIDATE_LIMIT:]
    )
    admitted = [
        (scores[pair], rank.section_id)
        for rank in attempted
        if (pair := digest_payload((key, rank.section_id))) in scores
        and scores[pair] >= identity.admission_threshold
    ]
    omission_detail = (
        "Reranker omitted candidates over its combined token limit."
        if any(rank.rerank_omission is not None for rank in annotated)
        else ""
    )
    return _NumericalSelection(
        annotated,
        tuple(section for _, section in sorted(admitted, reverse=True)),
        identity,
        " ".join(filter(None, (detail.strip(), omission_detail))),
    )

"""Select role-specific historical context from already captured compilation data."""

from __future__ import annotations

import codecs
from collections import ChainMap
from collections.abc import Callable, Iterator
from functools import lru_cache
from typing import Literal

from crewplane.core.config import MemorySettings
from crewplane.core.memory.policy import MAX_QUERY_CHARS, within_compilation_deadline
from crewplane.core.memory.query import (
    CapturedFileContribution,
    QueryContribution,
    QueryExclusion,
    TokenEdge,
    build_query,
    extend_token_edge,
    token_edge,
    trailing_token_context,
)
from crewplane.core.memory.retrieval import RoleRetrieval
from crewplane.core.memory.selection import MemorySelection
from crewplane.core.prompt_segments import PromptSegmentRole
from crewplane.core.workflow.keywords import ProviderRole
from crewplane.core.workflow.models import WorkflowNode

from .compile_state import CompileState, PreflightCompileOptions
from .compiled_records import (
    Fragment,
    PreflightExecutionNode,
    RenderPlan,
    RenderStream,
    WorkspaceFileSourceClass,
)
from .render_plans import (
    RenderTokenOccurrence,
    iter_node_render_token_occurrences,
)
from .source import PreflightWorkflowSource

type FileText = tuple[str, int, TokenEdge, str, str]
type FileTextReader = Callable[[str], FileText]


def default_learning_executor(
    source: PreflightWorkflowSource, compiled: list[PreflightExecutionNode]
) -> str | None:
    def declarations() -> Iterator[WorkflowNode]:
        for node in source.workflow.nodes:
            if template := source.foreach_templates.get(node.id):
                yield from (child.payload for child in template.nodes)
            else:
                yield node

    by_id = {node.id: node for node in compiled}
    return next(
        (
            provider.agent_config_key
            for node in declarations()
            if node.memory
            for provider in by_id[node.id].provider_records
            if provider.role == ProviderRole.EXECUTOR
        ),
        None,
    )


def capture_memory_roles(
    nodes: list[WorkflowNode],
    render_plans: list[RenderPlan],
    policy: MemorySettings,
    options: PreflightCompileOptions,
    state: CompileState,
) -> tuple[RoleRetrieval, ...]:
    enabled = {node.id: node for node in nodes if node.memory}
    if not enabled:
        return ()
    if options.memory_snapshot is None:
        raise ValueError("Opted-in compilation requires a supplied memory snapshot.")
    deadline = options.memory_deadline
    corpus = options.memory_snapshot
    occurrence_ids = {
        (entry.node_id, entry.target_role, entry.fragment_index): entry.occurrence_id
        for entry in within_compilation_deadline(state.token_catalog, deadline)
    }
    payloads = ChainMap(state.static_payloads, state.workspace_file_payloads)

    @lru_cache(maxsize=16)
    def file_text(content_ref: str) -> FileText:
        return _bounded_captured_text(payloads[content_ref], deadline)

    roles: list[RoleRetrieval] = []
    for render in within_compilation_deadline(render_plans, deadline):
        node = enabled.get(render.node_id or "")
        if node is None:
            continue
        scheduled = {provider.role for provider in node.providers}
        for stream in render.streams:
            if stream.target_role not in scheduled:
                continue
            if corpus.status == "unavailable":
                roles.append(
                    RoleRetrieval(
                        corpus,
                        node.id,
                        stream.target_role.value,
                        build_query(()),
                        policy.max_records,
                        policy.max_chars,
                        len(stream.fragments),
                    )
                )
                continue
            contributions, exclusions = _query_inputs(
                node, stream, options, state, file_text, occurrence_ids
            )
            if stream.target_role == ProviderRole.REVIEWER:
                reviewer_text = {
                    segment.content
                    for segment in node.prompt_segments
                    if segment.role != PromptSegmentRole.EXECUTOR
                }
                inherited = {
                    index
                    for index, segment in enumerate(node.prompt_segments)
                    if segment.role == PromptSegmentRole.EXECUTOR
                    and segment.content not in reviewer_text
                }
                for origin in render.streams:
                    if inherited and origin.target_role == ProviderRole.EXECUTOR:
                        intent, omitted = _query_inputs(
                            node,
                            origin,
                            options,
                            state,
                            file_text,
                            occurrence_ids,
                            inherited_segments=inherited,
                        )
                        contributions[:0] = intent
                        exclusions[:0] = omitted
                        break
            contributions.append(
                QueryContribution(kind="identifier", source="node", text=node.id)
            )
            roles.append(
                RoleRetrieval(
                    corpus,
                    node.id,
                    stream.target_role.value,
                    build_query(
                        tuple(contributions), tuple(exclusions), deadline=deadline
                    ),
                    policy.max_records,
                    policy.max_chars,
                    len(stream.fragments),
                )
            )
    return tuple(roles)


def append_memory_context(
    render_plan: RenderPlan, selections: dict[str, MemorySelection]
) -> RenderPlan:
    if not selections:
        return render_plan
    streams = []
    for stream in render_plan.streams:
        selection = selections.get(stream.target_role.value)
        fragments = list(stream.fragments)
        if selection is not None and selection.rendered:
            fragments.append(
                Fragment(
                    fragment_index=len(fragments),
                    kind="literal",
                    source_role=PromptSegmentRole.SHARED,
                    text=selection.rendered,
                )
            )
        streams.append(stream.model_copy(update={"fragments": fragments}))
    return render_plan.model_copy(update={"streams": streams})


def _query_inputs(
    node: WorkflowNode,
    stream: RenderStream,
    options: PreflightCompileOptions,
    state: CompileState,
    file_text: FileTextReader,
    occurrence_ids: dict[tuple[str, ProviderRole, int], str],
    inherited_segments: set[int] | None = None,
) -> tuple[list[QueryContribution], list[QueryExclusion]]:
    occurrences = {
        item.occurrence_id: item
        for item in iter_node_render_token_occurrences(node)
        if item.target_role == stream.target_role
    }
    contributions: list[QueryContribution] = []
    exclusions: list[QueryExclusion] = []
    previous_segment: int | None = None
    for fragment in within_compilation_deadline(
        stream.fragments, options.memory_deadline
    ):
        if fragment.kind == "literal":
            segment, start = state.literal_sources[
                node.id, stream.target_role.value, fragment.fragment_index
            ]
            if segment >= len(node.prompt_segments) or (
                inherited_segments is not None and segment not in inherited_segments
            ):
                previous_segment = None
                continue
            contribution: QueryContribution | QueryExclusion = QueryContribution(
                kind="literal",
                source=f"{node.id}:{stream.target_role.value}:{segment}",
                text=fragment.text or "",
                source_start=start,
            )
        else:
            occurrence_id = occurrence_ids.get(
                (node.id, stream.target_role, fragment.fragment_index)
            )
            if occurrence_id is None:
                raise ValueError(
                    "Captured memory query fragment has no occurrence metadata."
                )
            occurrence = occurrences[occurrence_id]
            segment = occurrence.segment_index
            if inherited_segments is not None and segment not in inherited_segments:
                continue
            contribution = _captured_contribution(
                occurrence, options, state, file_text, inherited_segments is not None
            )
        if isinstance(contribution, QueryExclusion):
            exclusions.append(contribution)
            previous_segment = None
        else:
            if segment == previous_segment:
                contribution = contribution.model_copy(update={"joins_previous": True})
            contributions.append(contribution)
            previous_segment = segment
    return contributions, exclusions


def _captured_contribution(
    occurrence: RenderTokenOccurrence,
    options: PreflightCompileOptions,
    state: CompileState,
    file_text: FileTextReader,
    inherited_by_reviewer: bool,
) -> QueryContribution | QueryExclusion:
    reference, identity = occurrence.reference, occurrence.occurrence_id
    if reference.kind == "env":
        return QueryExclusion(source=identity, reason="environment values are excluded")
    if reference.kind == "var":
        value = state.static_value_references[identity]
        if value.sensitive or value.value_handle is not None:
            return QueryExclusion(
                source=identity, reason="sensitive variable is excluded"
            )
        return QueryContribution(
            kind="variable", source=identity, text=value.value_stored or ""
        )
    if reference.kind == "file":
        if (
            inherited_by_reviewer
            and (locator := state.workspace_file_references.get(identity))
            and locator.source_class
            == WorkspaceFileSourceClass.PROJECT_INITIAL_THEN_CANDIDATE
        ):
            return QueryExclusion(
                source=identity, reason="runtime workspace file bytes are unavailable"
            )
        return _file_contribution(identity, "file", state, file_text)
    if reference.kind == "node":
        input_id = reference.node_id or ""
        if reference.artifact_name != "output":
            return QueryExclusion(
                source=identity,
                reason="runtime artifact metadata or findings are excluded",
            )
        if input_id in options.item_input_ids:
            return QueryExclusion(
                source=identity,
                reason="runtime collection item is unavailable during compilation",
            )
        input_identity = f"{input_id}:input:0"
        if (
            input_id in state.input_content_refs
            or input_id in state.input_workspace_file_locator_ids
        ):
            contribution = _file_contribution(input_identity, "input", state, file_text)
            return contribution.model_copy(update={"source": identity})
        return QueryExclusion(
            source=identity, reason="provider-generated or unavailable runtime output"
        )
    return QueryExclusion(source=identity, reason="unsupported query contribution")


def _file_contribution(
    identity: str,
    kind: Literal["file", "input"],
    state: CompileState,
    file_text: FileTextReader,
) -> QueryContribution | QueryExclusion:
    if identity in state.terminal_result_occurrences:
        return QueryExclusion(
            source=identity, reason="retained provider-generated output is excluded"
        )
    static = state.static_file_references.get(identity)
    if static is not None:
        content_ref = static.resource.content_ref
    else:
        locator = state.workspace_file_references.get(identity)
        if locator is None or locator.content_ref is None:
            return QueryExclusion(
                source=identity, reason="runtime workspace file bytes are unavailable"
            )
        content_ref = locator.content_ref
    text, source_chars, tail_start, tail_context, tail_suffix = file_text(content_ref)
    return CapturedFileContribution(
        kind=kind,
        source=identity,
        text=text,
        source_chars=source_chars,
        tail_start=tail_start,
        tail_context=tail_context,
        tail_suffix=tail_suffix,
    )


def _bounded_captured_text(payload: bytes, deadline: float | None) -> FileText:
    limit = MAX_QUERY_CHARS
    chunk_size = 4 * limit
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    view = memoryview(payload)
    text = decoder.decode(view[:chunk_size], final=len(view) <= chunk_size)
    tail = text[limit:]
    tail_start = token_edge(tail)
    tail_context = trailing_token_context(tail)
    tail_suffix = tail[-2:]
    length = len(text)
    for start in within_compilation_deadline(
        range(chunk_size, len(view), chunk_size), deadline
    ):
        end = start + chunk_size
        tail = decoder.decode(view[start:end], final=end >= len(view))
        length += len(tail)
        tail_start = extend_token_edge(tail_start, tail)
        tail_context = trailing_token_context(tail, tail_context)
        tail_suffix = (tail_suffix + tail[-2:])[-2:]
    return text[:limit], length, tail_start, tail_context, tail_suffix

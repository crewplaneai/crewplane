"""Select role-specific historical context from already captured compilation data."""

from __future__ import annotations

import codecs
import json
from collections import ChainMap
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING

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
from crewplane.core.prompt_segments import PromptSegmentRole
from crewplane.core.sensitive_names import is_sensitive_name
from crewplane.core.workflow.keywords import ProviderRole

from .compiled_records import Fragment, WorkspaceFileSourceClass
from .render_plans import iter_node_render_token_occurrences

if TYPE_CHECKING:
    from collections.abc import Iterator
    from typing import Literal

    from crewplane.architecture.contracts import JsonObject, JsonValue
    from crewplane.core.config import MemorySettings
    from crewplane.core.memory.query import MemoryQuery
    from crewplane.core.memory.sections import PreparedMemory
    from crewplane.core.memory.selection import MemorySelection
    from crewplane.core.workflow.models import WorkflowNode

    from .compile_state import CompileState, PreflightCompileOptions
    from .compiled_records import PreflightExecutionNode, RenderPlan, RenderStream
    from .render_plans import RenderTokenOccurrence
    from .source import PreflightWorkflowSource

_ITEM_UNAVAILABLE = "runtime collection item is unavailable during compilation"
_WORKSPACE_FILE_UNAVAILABLE = "runtime workspace file bytes are unavailable"

type FileText = tuple[
    str,  # Retained decoded prefix.
    int,  # Original decoded character count.
    TokenEdge,  # Leading edge of the omitted tail.
    str,  # Bounded trailing token context of that tail.
    str,  # Last two decoded characters of that tail.
]
type FileTextReader = Callable[[str], FileText]
type _QueryInput = QueryContribution | QueryExclusion
type _FragmentKey = tuple[str, ProviderRole, int]


def default_learning_executor(
    source: PreflightWorkflowSource, compiled: list[PreflightExecutionNode]
) -> str | None:
    """Select the first opted-in executor in node and foreach-template declaration order."""

    def declarations() -> Iterator[WorkflowNode]:
        for node in source.workflow.nodes:
            if template := source.foreach_templates.get(node.id):
                if node.items == []:
                    continue
                yield from (child.payload for child in template.nodes)
            else:
                yield node

    by_id = {node.id: node for node in compiled}
    for node in declarations():
        if not node.memory:
            continue
        for provider in by_id[node.id].provider_records:
            if provider.role == ProviderRole.EXECUTOR:
                return provider.agent_config_key
    return None


def capture_memory_roles(
    source: PreflightWorkflowSource,
    nodes: list[WorkflowNode],
    render_plans: list[RenderPlan],
    policy: MemorySettings,
    options: PreflightCompileOptions,
    state: CompileState,
) -> tuple[RoleRetrieval, ...]:
    """Capture scheduled roles in render order from the supplied memory snapshot.

    Opted-in nodes require a snapshot. An unavailable snapshot keeps roles
    present with empty queries and does not read their captured inputs.
    """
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
        return bounded_captured_text(payloads[content_ref], deadline)

    literal_items = {
        item.payload.id: group.items
        for group in source.workflow.nodes
        if isinstance(group.items, list) and group.id in source.foreach_templates
        for item in source.foreach_templates[group.id].nodes
    }
    context = _CaptureContext(
        corpus=corpus,
        policy=policy,
        source=source,
        literal_items=literal_items,
        options=options,
        state=state,
        file_text=file_text,
        occurrence_ids=occurrence_ids,
    )
    roles: list[RoleRetrieval] = []
    for render in within_compilation_deadline(render_plans, deadline):
        node = enabled.get(render.node_id or "")
        if node is not None:
            roles.extend(context.render_roles(node, render))
    return tuple(roles)


@dataclass(frozen=True)
class _CaptureContext:
    corpus: PreparedMemory
    policy: MemorySettings
    source: PreflightWorkflowSource
    literal_items: dict[str, list[JsonObject]]
    options: PreflightCompileOptions
    state: CompileState
    file_text: FileTextReader
    occurrence_ids: dict[_FragmentKey, str]

    def render_roles(
        self, node: WorkflowNode, render: RenderPlan
    ) -> Iterator[RoleRetrieval]:
        scheduled = {provider.role for provider in node.providers}
        items = self.literal_items.get(node.id)
        indices = range(len(items)) if items is not None else (None,)
        for index in indices:
            for stream in render.streams:
                if stream.target_role in scheduled:
                    yield self._capture_role(node, render, stream, index)

    def _capture_role(
        self,
        node: WorkflowNode,
        render: RenderPlan,
        stream: RenderStream,
        index: int | None,
    ) -> RoleRetrieval:
        if self.corpus.status == "available":
            query, task_inputs = _capture_role_inputs(self, node, render, stream, index)
        else:
            query, task_inputs = build_query(()), ()
        return RoleRetrieval(
            task_inputs=task_inputs,
            corpus=self.corpus,
            node_id=node.id,
            role=stream.target_role.value,
            item_index=index,
            query=query,
            max_records=self.policy.max_records,
            max_chars=self.policy.max_chars,
            append_after_fragment_count=len(stream.fragments),
        )


def _public_item(value: JsonValue) -> JsonValue:
    if isinstance(value, dict):
        return {
            key: _public_item(child)
            for key, child in value.items()
            if not is_sensitive_name(key)
        }
    if isinstance(value, list):
        return [_public_item(child) for child in value]
    return value


def _reviewer_inheritance(
    node: WorkflowNode, render: RenderPlan
) -> tuple[RenderStream, set[int]] | None:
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
    if not inherited:
        return None
    for origin in render.streams:
        if origin.target_role == ProviderRole.EXECUTOR:
            return origin, inherited
    return None


def _capture_role_inputs(
    context: _CaptureContext,
    node: WorkflowNode,
    render: RenderPlan,
    stream: RenderStream,
    index: int | None,
) -> tuple[MemoryQuery, tuple[QueryContribution, ...]]:
    description = context.source.workflow.description
    literal_item = context.literal_items[node.id][index] if index is not None else None
    inputs = _ordered_role_inputs(context, node, render, stream)
    contributions, exclusions = _position_exclusions(inputs)
    if literal_item is not None:
        contributions.append(_item_contribution(literal_item))
        exclusions = [e for e in exclusions if e.reason != _ITEM_UNAVAILABLE]
    if description:
        contributions.append(
            QueryContribution(kind="literal", source="workflow", text=description)
        )
    # Search uses bounded prefixes. The selector needs intact task and item values.
    task_inputs = tuple(contributions)
    node_id = QueryContribution(kind="identifier", source="node", text=node.id)
    query = build_query(
        (*task_inputs, node_id),
        tuple(exclusions),
        deadline=context.options.memory_deadline,
    )
    return query, task_inputs


def _ordered_role_inputs(
    context: _CaptureContext,
    node: WorkflowNode,
    render: RenderPlan,
    stream: RenderStream,
) -> list[_QueryInput]:
    inputs = _query_inputs(context, node, stream)
    if (
        stream.target_role == ProviderRole.REVIEWER
        and (inheritance := _reviewer_inheritance(node, render)) is not None
    ):
        origin, segments = inheritance
        inputs[:0] = _query_inputs(context, node, origin, segments)
    return inputs


def _position_exclusions(
    inputs: list[_QueryInput],
) -> tuple[list[QueryContribution], list[QueryExclusion]]:
    contributions: list[QueryContribution] = []
    exclusions: list[QueryExclusion] = []
    for item in inputs:
        if isinstance(item, QueryExclusion):
            exclusions.append(
                item.model_copy(update={"before_contribution": len(contributions)})
            )
        else:
            contributions.append(item)
    return contributions, exclusions


def _item_contribution(item: JsonValue) -> QueryContribution:
    text = json.dumps(
        _public_item(item), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return QueryContribution(kind="input", source="item", text=text)


def append_memory_context(
    render_plan: RenderPlan, selections: dict[str, MemorySelection]
) -> RenderPlan:
    """Return the original plan for no selections, or append nonempty text by role."""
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
    context: _CaptureContext,
    node: WorkflowNode,
    stream: RenderStream,
    inherited_segments: set[int] | None = None,
) -> list[_QueryInput]:
    role = stream.target_role
    occurrences = {
        item.occurrence_id: item
        for item in iter_node_render_token_occurrences(node)
        if item.target_role == role
    }
    inputs: list[_QueryInput] = []
    previous_segment: int | None = None
    for fragment in within_compilation_deadline(
        stream.fragments, context.options.memory_deadline
    ):
        resolved: tuple[int, _QueryInput] | None
        if fragment.kind == "literal":
            resolved = _literal_input(context, node, role, fragment, inherited_segments)
            if resolved is None:
                previous_segment = None
                continue
        else:
            key = (node.id, role, fragment.fragment_index)
            resolved = _token_input(context, key, occurrences, inherited_segments)
            if resolved is None:
                continue
        segment, contribution = resolved
        if isinstance(contribution, QueryExclusion):
            previous_segment = None
        else:
            if segment == previous_segment:
                contribution = contribution.model_copy(update={"joins_previous": True})
            previous_segment = segment
        inputs.append(contribution)
    return inputs


def _literal_input(
    context: _CaptureContext,
    node: WorkflowNode,
    role: ProviderRole,
    fragment: Fragment,
    inherited_segments: set[int] | None,
) -> tuple[int, QueryContribution] | None:
    segment, start = context.state.literal_sources[
        node.id, role.value, fragment.fragment_index
    ]
    if segment >= len(node.prompt_segments) or (
        inherited_segments is not None and segment not in inherited_segments
    ):
        return None
    return segment, QueryContribution(
        kind="literal",
        source=f"{node.id}:{role.value}:{segment}",
        text=fragment.text or "",
        source_start=start,
    )


def _token_input(
    context: _CaptureContext,
    key: _FragmentKey,
    occurrences: dict[str, RenderTokenOccurrence],
    inherited_segments: set[int] | None,
) -> tuple[int, _QueryInput] | None:
    occurrence_id = context.occurrence_ids.get(key)
    if occurrence_id is None:
        raise ValueError("Captured memory query fragment has no occurrence metadata.")
    occurrence = occurrences[occurrence_id]
    segment = occurrence.segment_index
    if inherited_segments is not None and segment not in inherited_segments:
        return None
    return segment, _captured_contribution(
        context, occurrence, inherited_segments is not None
    )


def _captured_contribution(
    context: _CaptureContext,
    occurrence: RenderTokenOccurrence,
    inherited_by_reviewer: bool,
) -> _QueryInput:
    state = context.state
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
            return QueryExclusion(source=identity, reason=_WORKSPACE_FILE_UNAVAILABLE)
        return _file_contribution(context, identity, "file")
    if reference.kind == "node":
        return _node_contribution(context, occurrence)
    return QueryExclusion(source=identity, reason="unsupported query contribution")


def _node_contribution(
    context: _CaptureContext, occurrence: RenderTokenOccurrence
) -> _QueryInput:
    reference, identity = occurrence.reference, occurrence.occurrence_id
    input_id = reference.node_id or ""
    if reference.artifact_name != "output":
        return QueryExclusion(
            source=identity, reason="runtime artifact metadata or findings are excluded"
        )
    if input_id in context.options.item_input_ids:
        return QueryExclusion(source=identity, reason=_ITEM_UNAVAILABLE)
    state = context.state
    if (
        input_id in state.input_content_refs
        or input_id in state.input_workspace_file_locator_ids
    ):
        contribution = _file_contribution(context, f"{input_id}:input:0", "input")
        return contribution.model_copy(update={"source": identity})
    return QueryExclusion(
        source=identity, reason="provider-generated or unavailable runtime output"
    )


def _file_contribution(
    context: _CaptureContext, identity: str, kind: Literal["file", "input"]
) -> _QueryInput:
    state = context.state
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
            return QueryExclusion(source=identity, reason=_WORKSPACE_FILE_UNAVAILABLE)
        content_ref = locator.content_ref
    prefix, decoded_chars, tail_edge, tail_context, tail_suffix = context.file_text(
        content_ref
    )
    return CapturedFileContribution(
        kind=kind,
        source=identity,
        text=prefix,
        source_chars=decoded_chars,
        tail_start=tail_edge,
        tail_context=tail_context,
        tail_suffix=tail_suffix,
    )


def bounded_captured_text(payload: bytes, deadline: float | None) -> FileText:
    """Return the bounded prefix, total decoded length, and omitted-tail hints."""
    limit = MAX_QUERY_CHARS
    chunk_size = 4 * limit
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    view = memoryview(payload)
    text = decoder.decode(view[:chunk_size], final=len(view) <= chunk_size)
    tail = text[limit:]
    tail_edge = token_edge(tail)
    tail_context = trailing_token_context(tail)
    tail_suffix = tail[-2:]
    decoded_chars = len(text)
    for start in within_compilation_deadline(
        range(chunk_size, len(view), chunk_size), deadline
    ):
        end = start + chunk_size
        tail = decoder.decode(view[start:end], final=end >= len(view))
        decoded_chars += len(tail)
        tail_edge = extend_token_edge(tail_edge, tail)
        tail_context = trailing_token_context(tail, tail_context)
        tail_suffix = (tail_suffix + tail[-2:])[-2:]
    prefix = text[:limit]
    return prefix, decoded_chars, tail_edge, tail_context, tail_suffix

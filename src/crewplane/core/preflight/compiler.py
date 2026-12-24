from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from crewplane.core.config import Config
from crewplane.core.memory.lexical import LexicalCorpus
from crewplane.core.memory.policy import (
    remaining_compilation_time,
    within_compilation_deadline,
)
from crewplane.core.memory.recall import empty_selections
from crewplane.core.memory.retrieval import select_lexical_sections, select_sections
from crewplane.core.memory.selection import MemorySelection
from crewplane.core.workflow.collections import collection_reference
from crewplane.core.workflow.graph import topological_waves
from crewplane.core.workflow.models import WorkflowPlan

from .compile_state import (
    CompileState,
    PreflightCompileOptions,
    append_diagnostic,
    extend_diagnostics,
    has_errors,
)
from .compiled_records import DependencyEdge, PreflightExecutionNode, RenderPlan
from .dependency_edges import append_dependency_edge
from .diagnostics import PreflightDiagnosticCode, PreflightDiagnosticPhase
from .execution_nodes import compile_execution_node, nodes_with_graph_dependencies
from .foreach.compilation import compilation_source, finish_foreach_preview
from .foreach.prompts import with_collection_constraints
from .memory import (
    append_memory_context,
    capture_memory_roles,
    default_learning_executor,
)
from .models import PreflightCompilationPreview
from .plan_contract_artifacts import validate_artifact_contract_uniqueness
from .plan_signatures import (
    effective_runtime_config_signature_for_plan,
    workflow_signature,
)
from .prompt_transport_warnings import collect_prompt_transport_warnings
from .render_plans import (
    apply_env_policy,
    apply_file_policy,
    apply_var_policy,
    compile_render_plan,
)
from .runtime_config import RuntimeConfigSnapshot
from .runtime_config.capture import (
    finalize_fingerprints,
    runtime_snapshot_with_effective_sensitive_paths,
)
from .secrets import FINGERPRINT_PAYLOAD_VERSION
from .source import PreflightWorkflowSource
from .staging import CapturedCompilation
from .validation import (
    collect_preflight_policy_diagnostics,
    collect_preflight_provider_reference_diagnostics,
    collect_preflight_workflow_reference_diagnostics,
)
from .value_fingerprints import (
    persisted_value_fingerprints,
)
from .variables import build_builtin_template_variables
from .workspace.records import workspace_policy_records
from .workspace.snapshot_guard import append_missing_workspace_snapshot_diagnostic


def compile_preflight_preview(
    source: PreflightWorkflowSource,
    config: Config,
    runtime_snapshot: RuntimeConfigSnapshot,
    options: PreflightCompileOptions,
) -> PreflightCompilationPreview:
    """Compile a preview with in-memory lexical recall from a supplied snapshot."""
    snapshot = options.memory_snapshot
    if snapshot is not None and snapshot.engine != "memory":
        snapshot = replace(snapshot, engine="memory")
        options = replace(options, memory_snapshot=snapshot)
    captured = capture_preflight(source, config, runtime_snapshot, options)
    if isinstance(captured, PreflightCompilationPreview):
        return captured
    corpus = LexicalCorpus(snapshot.sections if snapshot is not None else ())
    return finalize_preflight(
        captured,
        tuple(
            select_lexical_sections(role, corpus.rank(role.query))
            if role.eligible
            else select_sections(role)
            for role in within_compilation_deadline(
                captured.memory_roles, options.memory_deadline
            )
        ),
    )


def capture_preflight(
    source: PreflightWorkflowSource,
    config: Config,
    runtime_snapshot: RuntimeConfigSnapshot,
    options: PreflightCompileOptions,
) -> CapturedCompilation | PreflightCompilationPreview:
    """Capture templates and static inputs once, without an executable plan."""
    source = source.with_memory_setting(config.settings.memory.enabled)
    try:
        inventory = compilation_source(source, config)
    except ValueError as exc:
        return failed_preflight(source, runtime_snapshot, options, str(exc))
    options = replace(
        options,
        item_input_ids=frozenset(
            template.item_node_id for template in source.foreach_templates.values()
        ),
    )
    if options.memory_deadline is not None:
        remaining_compilation_time(options.memory_deadline)
    return _capture_preflight_inventory(
        source, inventory, config, runtime_snapshot, options
    )


def failed_preflight(
    source: PreflightWorkflowSource,
    runtime_snapshot: RuntimeConfigSnapshot,
    options: PreflightCompileOptions,
    message: str,
) -> PreflightCompilationPreview:
    state = CompileState(diagnostics=list(options.additional_diagnostics))
    append_diagnostic(
        state,
        PreflightDiagnosticCode.PREFLIGHT_VALIDATION,
        PreflightDiagnosticPhase.VALIDATION,
        message,
    )
    return _build_preview(source, runtime_snapshot, options, state, [])


def _capture_preflight_inventory(
    original: PreflightWorkflowSource,
    source: PreflightWorkflowSource,
    config: Config,
    runtime_snapshot: RuntimeConfigSnapshot,
    options: PreflightCompileOptions,
) -> CapturedCompilation | PreflightCompilationPreview:
    """Compile a parsed workflow source into the runtime execution contract."""

    workflow = source.workflow
    effective_options = options.with_source_metadata(source)
    state = CompileState()
    _collect_validation_diagnostics(workflow, config, effective_options, state)
    collect_prompt_transport_warnings(config, state)
    execution_order = _execution_order(workflow, state)
    if has_errors(state):
        return _build_preview(
            source,
            runtime_snapshot,
            effective_options,
            state,
            execution_order,
        )

    variables = build_builtin_template_variables(effective_options.project_root)
    variables.update(effective_options.runtime_variables)
    apply_file_policy(workflow, effective_options, state)
    if has_errors(state):
        return _build_preview(
            source,
            runtime_snapshot,
            effective_options,
            state,
            execution_order,
        )

    apply_env_policy(workflow, variables, effective_options, state)
    if has_errors(state):
        return _build_preview(
            source,
            runtime_snapshot,
            effective_options,
            state,
            execution_order,
        )

    apply_var_policy(workflow, variables, effective_options, state)
    if has_errors(state):
        return _build_preview(
            source,
            runtime_snapshot,
            effective_options,
            state,
            execution_order,
        )

    runtime_snapshot = runtime_snapshot_with_effective_sensitive_paths(
        workflow,
        config,
        runtime_snapshot,
    )
    runtime_snapshot = finalize_fingerprints(
        runtime_snapshot,
        effective_options,
        state,
    )
    if has_errors(state):
        return _build_preview(
            source,
            runtime_snapshot,
            effective_options,
            state,
            execution_order,
        )

    render_plans = _capture_template_plans(workflow, effective_options, state)
    roles = (
        ()
        if has_errors(state)
        else capture_memory_roles(
            original,
            workflow.nodes,
            render_plans,
            config.settings.memory,
            effective_options,
            state,
        )
    )
    nodes, dependency_graph = _compile_execution_nodes(
        workflow,
        config,
        runtime_snapshot,
        effective_options,
        state,
        render_plans,
    )
    try:
        validate_artifact_contract_uniqueness(nodes)
    except ValueError as exc:
        append_diagnostic(
            state,
            PreflightDiagnosticCode.PREFLIGHT_VALIDATION,
            PreflightDiagnosticPhase.VALIDATION,
            str(exc),
        )
    if has_errors(state):
        return _build_preview(
            source,
            runtime_snapshot,
            effective_options,
            state,
            execution_order,
            nodes,
            render_plans,
            dependency_graph,
        )
    captured = CapturedCompilation(
        original,
        source,
        config,
        runtime_snapshot,
        effective_options,
        state,
        execution_order,
        render_plans,
        roles,
        nodes,
        dependency_graph,
        default_learning_executor(original, nodes),
    )
    if original.foreach_templates:
        try:
            from .foreach.compilation import validate_literal_expansions

            validate_literal_expansions(structural_preview(captured), effective_options)
        except ValueError as exc:
            return failed_capture(captured, str(exc))
    return captured


def structural_preview(
    captured: CapturedCompilation, pending_memory_roles: int = 0
) -> PreflightCompilationPreview:
    """Describe structure without assigning a final workflow signature."""
    preview = _build_preview(
        captured.inventory,
        captured.runtime_snapshot,
        captured.options,
        captured.state,
        captured.execution_order,
        captured.nodes,
        captured.render_plans,
        captured.dependency_graph,
    )
    preview.memory_selections = [
        select_sections(role) for role in captured.memory_roles
    ]
    preview.default_memory_extractor = captured.default_memory_extractor
    if pending_memory_roles:
        preview.pending_memory_roles = pending_memory_roles
        preview.memory_recall_completed = False
    return finish_foreach_preview(captured.source, preview)


def failed_capture(
    captured: CapturedCompilation, message: str
) -> PreflightCompilationPreview:
    append_diagnostic(
        captured.state,
        PreflightDiagnosticCode.PREFLIGHT_VALIDATION,
        PreflightDiagnosticPhase.VALIDATION,
        message,
    )
    return _build_preview(
        captured.source,
        captured.runtime_snapshot,
        captured.options,
        captured.state,
        captured.execution_order,
    )


def finalize_preflight(
    captured: CapturedCompilation,
    selections: tuple[MemorySelection, ...],
    recall_completed: bool = True,
    validate_preview: Callable[[PreflightCompilationPreview, float | None], None]
    | None = None,
) -> PreflightCompilationPreview:
    """Commit only a validated preview, discarding timed-out recall work."""
    if not captured.memory_roles and captured.options.memory_deadline is not None:
        captured = replace(
            captured, options=replace(captured.options, memory_deadline=None)
        )
    deadline = captured.options.memory_deadline

    def validated_preview(
        capture: CapturedCompilation,
        selected: tuple[MemorySelection, ...],
        completed: bool,
    ) -> PreflightCompilationPreview:
        preview = _freeze_preview(capture, selected, completed)
        if validate_preview is not None:
            validate_preview(preview, capture.options.memory_deadline)
        return preview

    if recall_completed or deadline is None:
        try:
            return validated_preview(captured, selections, recall_completed)
        except TimeoutError:
            if deadline is None:
                raise
            if not captured.options.memory_cache_writable:
                pending = sum(role.eligible for role in captured.memory_roles)
                if pending:
                    return structural_preview(captured, pending)
            selections = empty_selections(captured.memory_roles)

    append_diagnostic(
        captured.state,
        PreflightDiagnosticCode.PREFLIGHT_VALIDATION,
        PreflightDiagnosticPhase.VALIDATION,
        "Project memory recall failed. Continuing without recalled lessons.",
        severity="warning",
    )
    fallback = replace(
        captured, options=replace(captured.options, memory_deadline=None)
    )
    return validated_preview(fallback, selections, False)


def _freeze_preview(
    captured: CapturedCompilation,
    selections: tuple[MemorySelection, ...],
    recall_completed: bool,
) -> PreflightCompilationPreview:
    captured.validate_selections(selections)
    source, runtime_snapshot = captured.inventory, captured.runtime_snapshot
    effective_options, state = captured.options, captured.state
    execution_order = captured.execution_order
    state = replace(state, memory_selections=list(selections))
    by_node: dict[str, dict[str, MemorySelection]] = {}
    for selection in selections:
        if selection.item_index is not None:
            continue
        by_node.setdefault(selection.node_id, {})[selection.role] = selection
    render_plans = [
        append_memory_context(render, by_node.get(render.node_id or "", {}))
        for render in within_compilation_deadline(
            captured.render_plans, effective_options.memory_deadline
        )
    ]
    nodes, dependency_graph = captured.nodes, captured.dependency_graph
    value_fingerprints = persisted_value_fingerprints(state)
    runtime_snapshot = runtime_snapshot.model_copy(
        update={
            "effective_runtime_config_signature": (
                effective_runtime_config_signature_for_plan(runtime_snapshot, nodes)
            )
        }
    )
    compiled_workflow_signature = workflow_signature(
        source=source,
        options=effective_options,
        runtime_snapshot=runtime_snapshot,
        render_plans=render_plans,
        static_resources=state.static_resources,
        workspace_file_locators=state.workspace_file_locators,
        token_catalog=state.token_catalog,
        dependency_graph=dependency_graph,
        nodes=nodes,
        value_fingerprints=value_fingerprints,
        memory_selections=state.memory_selections,
        memory_recall_completed=recall_completed,
    )
    preview = _build_preview(
        source,
        runtime_snapshot,
        effective_options,
        state,
        execution_order,
        nodes,
        render_plans,
        dependency_graph,
        compiled_workflow_signature,
    )

    preview.default_memory_extractor = captured.default_memory_extractor
    preview.memory_recall_completed = recall_completed
    return (
        finish_foreach_preview(captured.source, preview)
        if captured.source.foreach_templates
        else preview
    )


def _capture_template_plans(
    workflow: WorkflowPlan, options: PreflightCompileOptions, state: CompileState
) -> list[RenderPlan]:
    render_plans = []
    for node in within_compilation_deadline(
        with_collection_constraints(workflow).nodes, options.memory_deadline
    ):
        for dependency in node.needs:
            append_dependency_edge(state, dependency, node.id, None)
        if node.mode == "foreach" and isinstance(node.items, str):
            producer, artifact = collection_reference(node.items)
            append_dependency_edge(state, producer, node.id, artifact)
        render = compile_render_plan(node, options, state)
        if render is not None:
            render_plans.append(render)
    return render_plans


def _compile_execution_nodes(
    workflow: WorkflowPlan,
    config: Config,
    runtime_snapshot: RuntimeConfigSnapshot,
    options: PreflightCompileOptions,
    state: CompileState,
    render_plans: list[RenderPlan],
) -> tuple[list[PreflightExecutionNode], list[DependencyEdge]]:
    renders = {render.node_id: render for render in render_plans}
    constrained = with_collection_constraints(workflow)
    workspace_records = workspace_policy_records(constrained, config, runtime_snapshot)
    nodes = [
        compile_execution_node(
            node,
            config,
            runtime_snapshot,
            options,
            renders.get(node.id),
            state,
            workspace_records.get(node.id),
        )
        for node in within_compilation_deadline(
            constrained.nodes, options.memory_deadline
        )
    ]
    dependency_graph = list(state.dependency_edges.values())
    return nodes_with_graph_dependencies(nodes, dependency_graph), dependency_graph


def _build_preview(
    source: PreflightWorkflowSource,
    runtime_snapshot: RuntimeConfigSnapshot,
    options: PreflightCompileOptions,
    state: CompileState,
    execution_order: list[str],
    nodes: list[PreflightExecutionNode] | None = None,
    render_plans: list[RenderPlan] | None = None,
    dependency_graph: list[DependencyEdge] | None = None,
    compiled_workflow_signature: str | None = None,
) -> PreflightCompilationPreview:
    resolved_nodes = nodes or []
    resolved_render_plans = render_plans or []
    resolved_dependency_graph = dependency_graph or []
    value_fingerprints = persisted_value_fingerprints(state)
    workflow = source.workflow
    return PreflightCompilationPreview(
        workflow_name=workflow.name,
        workflow_signature=compiled_workflow_signature,
        execution_order=execution_order,
        nodes=resolved_nodes,
        render_plans=resolved_render_plans,
        memory_selections=state.memory_selections,
        static_resources=state.static_resources,
        workspace_file_locators=state.workspace_file_locators,
        token_catalog=state.token_catalog,
        dependency_graph=resolved_dependency_graph,
        diagnostics=state.diagnostics,
        runtime_config_snapshot=runtime_snapshot,
        effective_runtime_config_signature=runtime_snapshot.effective_runtime_config_signature,
        workspace_source=options.workspace_source_snapshot,
        value_fingerprints=value_fingerprints,
        fingerprint_metadata={
            "payload_version": FINGERPRINT_PAYLOAD_VERSION,
            "sensitive_values_required": state.sensitive_values_required,
            "fingerprint_key_persisted": state.fingerprint_key_persisted,
            "persisted_key_path": (
                (options.state_dir / "preflight" / "fingerprint.key").as_posix()
                if state.sensitive_values_required and state.fingerprint_key_persisted
                else None
            ),
        },
        secret_context=state.secret_context,
        static_file_payloads=state.static_payloads,
        workspace_file_payloads=state.workspace_file_payloads,
    )


def _collect_validation_diagnostics(
    workflow: WorkflowPlan,
    config: Config,
    options: PreflightCompileOptions,
    state: CompileState,
) -> None:
    if any(node.memory for node in workflow.nodes) and options.memory_snapshot is None:
        append_diagnostic(
            state,
            PreflightDiagnosticCode.PREFLIGHT_VALIDATION,
            PreflightDiagnosticPhase.VALIDATION,
            "Opted-in compilation requires a supplied memory snapshot.",
        )
    extend_diagnostics(
        state, collect_preflight_workflow_reference_diagnostics(workflow)
    )
    extend_diagnostics(
        state,
        collect_preflight_provider_reference_diagnostics(workflow, config),
    )
    extend_diagnostics(state, collect_preflight_policy_diagnostics(workflow, config))
    extend_diagnostics(state, options.additional_diagnostics)
    append_missing_workspace_snapshot_diagnostic(workflow, config, options, state)
    for message in options.additional_validation_errors:
        append_diagnostic(
            state,
            code=PreflightDiagnosticCode.PROVIDER_CLI,
            phase=PreflightDiagnosticPhase.VALIDATION,
            message=message,
        )
    for message in options.additional_validation_warnings:
        append_diagnostic(
            state,
            code=PreflightDiagnosticCode.PROVIDER_CLI,
            phase=PreflightDiagnosticPhase.VALIDATION,
            message=message,
            severity="warning",
        )


def _execution_order(workflow: WorkflowPlan, state: CompileState) -> list[str]:
    try:
        return [node_id for wave in topological_waves(workflow) for node_id in wave]
    except ValueError as exc:
        append_diagnostic(
            state,
            code=PreflightDiagnosticCode.DAG,
            phase=PreflightDiagnosticPhase.REFERENCE,
            message=str(exc),
        )
        return [node.id for node in workflow.nodes]

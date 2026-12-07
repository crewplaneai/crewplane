from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NotRequired, TypedDict

from crewplane.core.memory.sections import PreparedMemory
from crewplane.core.memory.selection import MemorySelection
from crewplane.core.workflow.models import WorkflowNode
from crewplane.core.workflow.source_locations import SourceSpan

from .compiled_records import (
    DependencyEdge,
    StaticResource,
    TokenCatalogEntry,
    WorkspaceFileLocator,
)
from .diagnostics import (
    PreflightDiagnostic,
    PreflightDiagnosticCode,
    PreflightDiagnosticPhase,
)
from .models import WorkspaceSourceSnapshot
from .references import TemplateReference
from .secrets import FingerprintKeyCache, FingerprintKeyPolicy, SecretContext
from .source import PreflightWorkflowSource

if TYPE_CHECKING:
    from crewplane.architecture.ports import TerminalHistoryReaderPort


@dataclass(frozen=True)
class ResolvedStaticFileReference:
    resource: StaticResource
    token_signature: str


@dataclass(frozen=True)
class ResolvedStaticValueReference:
    kind: Literal["env", "var"]
    key: str
    sensitive: bool
    value_handle: str | None
    value_stored: str | None
    fingerprint: str | None
    token_signature: str


@dataclass(frozen=True)
class PreflightCompileOptions:
    project_root: Path
    state_dir: Path
    node_source_roots: dict[str, Path] = field(default_factory=dict)
    node_source_files: dict[str, Path] = field(default_factory=dict)
    node_source_spans: dict[str, SourceSpan] = field(default_factory=dict)
    prompt_segment_spans: dict[str, tuple[SourceSpan, ...]] = field(
        default_factory=dict
    )
    item_input_ids: frozenset[str] = frozenset()
    allowed_template_paths: tuple[Path, ...] = ()
    terminal_history_reader: TerminalHistoryReaderPort | None = None
    runtime_variables: dict[str, str] = field(default_factory=dict)
    environment: dict[str, str] | None = None
    fingerprint_key_policy: FingerprintKeyPolicy = "read_only"
    fingerprint_key_cache: FingerprintKeyCache = field(
        default_factory=FingerprintKeyCache
    )
    additional_validation_errors: tuple[str, ...] = ()
    additional_validation_warnings: tuple[str, ...] = ()
    additional_diagnostics: tuple[PreflightDiagnostic, ...] = ()
    workspace_source_snapshot: WorkspaceSourceSnapshot | None = None
    memory_snapshot: PreparedMemory | None = None
    memory_cache_writable: bool = False
    memory_deadline: float | None = None

    def with_source_metadata(
        self,
        source: PreflightWorkflowSource,
    ) -> PreflightCompileOptions:
        project_root = self.project_root.resolve(strict=False)
        node_source_files = {
            node_id: source_path.resolve(strict=False)
            for node_id, source_path in source.node_source_paths.items()
        }
        return replace(
            self,
            node_source_roots={node_id: project_root for node_id in node_source_files},
            node_source_files=node_source_files,
            node_source_spans={
                node_id: span.copy()
                for node_id, span in source.node_source_spans.items()
            },
            prompt_segment_spans={
                node_id: tuple(spans)
                for node_id, spans in source.prompt_segment_spans.items()
            },
        )


class ValueFingerprintRecord(TypedDict):
    kind: str
    key: str
    sensitive: str
    value: NotRequired[str]
    fingerprint_payload_version: NotRequired[str]
    fingerprint: NotRequired[str]


@dataclass
class CompileState:
    literal_sources: dict[tuple[str, str, int], tuple[int, int]] = field(
        default_factory=dict
    )
    memory_selections: list[MemorySelection] = field(default_factory=list)
    terminal_result_occurrences: set[str] = field(default_factory=set)
    diagnostics: list[PreflightDiagnostic] = field(default_factory=list)
    diagnostic_keys: set[tuple[str, str, str | None, str | None, str]] = field(
        default_factory=set
    )
    token_catalog: list[TokenCatalogEntry] = field(default_factory=list)
    static_resources: list[StaticResource] = field(default_factory=list)
    static_payloads: dict[str, bytes] = field(default_factory=dict)
    workspace_file_payloads: dict[str, bytes] = field(default_factory=dict)
    static_file_references: dict[str, ResolvedStaticFileReference] = field(
        default_factory=dict
    )
    static_value_references: dict[str, ResolvedStaticValueReference] = field(
        default_factory=dict
    )
    dependency_edges: dict[tuple[str, str, str | None], DependencyEdge] = field(
        default_factory=dict
    )
    secret_context: SecretContext = field(default_factory=SecretContext)
    sensitive_values_required: bool = False
    fingerprint_key: bytes | None = None
    fingerprint_key_persisted: bool = False
    value_fingerprints: list[ValueFingerprintRecord] = field(default_factory=list)
    input_content_refs: dict[str, str] = field(default_factory=dict)
    input_workspace_file_locator_ids: dict[str, str] = field(default_factory=dict)
    input_source_tokens: dict[str, TemplateReference] = field(default_factory=dict)
    workspace_file_references: dict[str, WorkspaceFileLocator] = field(
        default_factory=dict
    )
    workspace_file_locators: list[WorkspaceFileLocator] = field(default_factory=list)


def append_multiline_diagnostics(
    state: CompileState,
    phase: PreflightDiagnosticPhase,
    message: str,
) -> None:
    for line in message.splitlines():
        if not line.strip():
            continue
        append_diagnostic(
            state,
            code=PreflightDiagnosticCode.PREFLIGHT_VALIDATION,
            phase=phase,
            message=line,
        )


def has_errors(state: CompileState) -> bool:
    return any(diagnostic.severity == "error" for diagnostic in state.diagnostics)


def append_diagnostic(
    state: CompileState,
    code: PreflightDiagnosticCode,
    phase: PreflightDiagnosticPhase,
    message: str,
    node_id: str | None = None,
    path: str | None = None,
    severity: Literal["error", "warning"] = "error",
) -> None:
    diagnostic = PreflightDiagnostic(
        code=code,
        phase=phase,
        node_id=node_id,
        path=path,
        message=message,
        severity=severity,
    )
    _append_new_diagnostic(state, diagnostic)


def extend_diagnostics(
    state: CompileState,
    diagnostics: tuple[PreflightDiagnostic, ...],
) -> None:
    for diagnostic in diagnostics:
        _append_new_diagnostic(state, diagnostic)


def _append_new_diagnostic(
    state: CompileState, diagnostic: PreflightDiagnostic
) -> None:
    key = diagnostic_key(diagnostic)
    if key in state.diagnostic_keys:
        return
    state.diagnostic_keys.add(key)
    state.diagnostics.append(diagnostic)


def diagnostic_key(
    diagnostic: PreflightDiagnostic,
) -> tuple[str, str, str | None, str | None, str]:
    return (
        diagnostic.code,
        diagnostic.phase,
        diagnostic.node_id,
        diagnostic.path,
        diagnostic.message,
    )


def module_id(node: WorkflowNode, options: PreflightCompileOptions) -> str | None:
    source_file = options.node_source_files.get(node.id)
    if source_file is None:
        return None
    resolved_source = source_file.resolve(strict=False)
    try:
        return resolved_source.relative_to(options.project_root).as_posix()
    except ValueError:
        return resolved_source.as_posix()


def source_root(node: WorkflowNode, options: PreflightCompileOptions) -> Path:
    return options.node_source_roots.get(node.id, options.project_root).resolve(
        strict=False
    )


def source_file(node: WorkflowNode, options: PreflightCompileOptions) -> str | None:
    source_path = options.node_source_files.get(node.id)
    return source_path.as_posix() if source_path is not None else None


def node_source_span(
    node: WorkflowNode,
    options: PreflightCompileOptions,
) -> SourceSpan | None:
    span = options.node_source_spans.get(node.id)
    return span.copy() if span is not None else None


def token_source_span(
    node: WorkflowNode,
    options: PreflightCompileOptions,
    segment_index: int,
    reference: TemplateReference,
) -> SourceSpan | None:
    segment_span = prompt_segment_span(node, options, segment_index)
    if segment_span is None:
        return None
    segment_content = node.prompt_segments[segment_index].content
    prefix = segment_content[: reference.start]
    end_prefix = segment_content[: reference.end]
    return {
        "start_line": segment_span["start_line"] + prefix.count("\n"),
        "start_column": column_at_offset(prefix),
        "end_line": segment_span["start_line"] + end_prefix.count("\n"),
        "end_column": column_at_offset(end_prefix),
    }


def prompt_segment_span(
    node: WorkflowNode,
    options: PreflightCompileOptions,
    segment_index: int,
) -> SourceSpan | None:
    spans = options.prompt_segment_spans.get(node.id, ())
    if segment_index >= len(spans):
        return None
    return spans[segment_index].copy()


def column_at_offset(text: str) -> int:
    return len(text.rsplit("\n", 1)[-1])


def allowed_template_paths(options: PreflightCompileOptions) -> tuple[Path, ...]:
    return tuple(
        path.expanduser().resolve(strict=False)
        for path in options.allowed_template_paths
    )

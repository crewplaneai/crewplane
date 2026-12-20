from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping, Set
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, Protocol, TypedDict, cast, get_args

from crewplane.core.value_checks import (
    is_nonnegative_int,
    is_strict_int,
    positive_strict_int,
)
from crewplane.core.workflow.keywords import ProviderRole

from .checks import CheckCapture
from .invocation_failures import InvocationFailureSummary
from .json import JsonObject
from .logging import LogLevel

# Config imports these contracts, so keep AgentConfig type-only to avoid a cycle.
if TYPE_CHECKING:
    from crewplane.core.config import AgentConfig


class ProviderKind(StrEnum):
    """Provider behavior families recognized by built-in invoker adapters."""

    CLAUDE = "claude"
    CODEX = "codex"
    COPILOT = "copilot"
    GEMINI = "gemini"
    KILO = "kilo"
    PI = "pi"
    DEEPSEEK = "deepseek"
    OPENCODE = "opencode"
    ANTIGRAVITY = "antigravity"
    GENERIC = "generic"


SUPPORTED_PROVIDER_KINDS = tuple(ProviderKind)
SUPPORTED_PROVIDER_KIND_VALUES = tuple(kind.value for kind in SUPPORTED_PROVIDER_KINDS)
SUPPORTED_PROVIDER_KIND_VALUE_SET = frozenset(SUPPORTED_PROVIDER_KIND_VALUES)

PromptTransport = Literal["stdin", "argv"]
OutputExtractionStatus = Literal["success", "missing", "malformed", "provider_error"]
ProviderUsageStatus = Literal["full", "partial", "none", "malformed"]
InvocationCostConfidence = Literal["full", "partial", "none"]
AggregateCostConfidence = Literal["full", "partial", "none", "mixed"]
InvocationProcessStatus = Literal["started", "exited"]
LogPresentationFormat = Literal["plain", "json_lines", "json_object"]
InvocationSourceKind = Literal["project", "node", "candidate"]
InvocationWorktreeContractMode = Literal["blob_exact"]
InvocationWorkspaceKind = Literal["worktree", "snapshot"]
InvocationWorkspaceMaterialization = Literal[
    "snapshot_checkout",
    "worktree_checkout",
]
InvokerWorkspaceLaunchMode = Literal[
    "runtime_command_runner",
    "mock_no_child_process",
]

_LOG_PRESENTATION_FORMATS: frozenset[str] = frozenset(get_args(LogPresentationFormat))
_LOG_PRESENTATION_PROFILE_PATTERN = re.compile(r"^[a-z0-9_.-]+$")
_MAX_LOG_PRESENTATION_PROFILE_LENGTH = 64


def reduce_cost_confidences(
    confidences: Set[InvocationCostConfidence],
) -> AggregateCostConfidence:
    """Combine distinct invocation confidences without discarding unknown cost."""
    if not confidences or confidences == {"none"}:
        return "none"
    if confidences == {"full"}:
        return "full"
    if confidences <= {"full", "partial"} and "partial" in confidences:
        return "partial"
    return "mixed"


def _add_exact_counter(current: int | None, additional: int | None) -> int | None:
    if current is None or additional is None:
        return None
    return current + additional


TokenBucket = Literal[
    "input",
    "cached_input",
    "cache_write",
    "output",
    "reasoning",
    "total",
]
TOKEN_BUCKETS: tuple[TokenBucket, ...] = get_args(TokenBucket)


@dataclass(frozen=True)
class ProviderTokenUsage:
    """Provider-reported token buckets, where ``None`` means unknown."""

    input: int | None = None
    cached_input: int | None = None
    cache_write: int | None = None
    output: int | None = None
    reasoning: int | None = None
    total: int | None = None

    def as_dict(self) -> dict[str, int | None]:
        """Return a new mutable mapping of token bucket values."""
        return {bucket: getattr(self, bucket) for bucket in TOKEN_BUCKETS}

    def has_any_value(self) -> bool:
        return any(value is not None for value in self.as_dict().values())

    def add_exact(self, additional: ProviderTokenUsage) -> ProviderTokenUsage:
        """Return exact bucket sums, preserving unknown contributions."""
        return ProviderTokenUsage(
            input=_add_exact_counter(self.input, additional.input),
            cached_input=_add_exact_counter(
                self.cached_input,
                additional.cached_input,
            ),
            cache_write=_add_exact_counter(
                self.cache_write,
                additional.cache_write,
            ),
            output=_add_exact_counter(self.output, additional.output),
            reasoning=_add_exact_counter(self.reasoning, additional.reasoning),
            total=_add_exact_counter(self.total, additional.total),
        )


class InvocationEventFields(TypedDict, total=False):
    """Keyword fields persisted with terminal invocation events."""

    attempt_count: int
    cli_captured: bool
    output_extraction_status: OutputExtractionStatus
    provider_usage_status: ProviderUsageStatus
    provider_usage_report_count: int | None
    provider_tokens: dict[str, int | None]
    visible_estimate_tokens: int | None
    visible_estimate_method: str | None
    visible_estimate_is_lower_bound: bool
    configured_cost_usd: float | None
    invocation_cost_confidence: InvocationCostConfidence
    usage_parse_error: str | None


@dataclass(frozen=True)
class InvocationUsage:
    """Normalized usage and cost evidence for one terminal invocation."""

    attempt_count: int
    cli_captured: bool
    output_extraction_status: OutputExtractionStatus
    provider_usage_status: ProviderUsageStatus
    provider_tokens: Mapping[str, int | None]
    visible_estimate_tokens: int | None
    visible_estimate_method: str | None
    visible_estimate_is_lower_bound: bool
    configured_cost_usd: float | None
    invocation_cost_confidence: InvocationCostConfidence
    usage_parse_error: str | None
    provider_usage_report_count: int | None = None

    def __post_init__(self) -> None:
        report_count = self.provider_usage_report_count
        if report_count is not None and not is_nonnegative_int(report_count):
            raise ValueError(
                "provider_usage_report_count must be a non-negative integer"
            )
        object.__setattr__(
            self,
            "provider_tokens",
            MappingProxyType(dict(self.provider_tokens)),
        )

    def as_event_fields(self) -> InvocationEventFields:
        """Return a JSON-compatible shallow copy for event persistence."""
        return {
            "attempt_count": self.attempt_count,
            "cli_captured": self.cli_captured,
            "output_extraction_status": self.output_extraction_status,
            "provider_usage_status": self.provider_usage_status,
            "provider_usage_report_count": self.provider_usage_report_count,
            "provider_tokens": dict(self.provider_tokens),
            "visible_estimate_tokens": self.visible_estimate_tokens,
            "visible_estimate_method": self.visible_estimate_method,
            "visible_estimate_is_lower_bound": self.visible_estimate_is_lower_bound,
            "configured_cost_usd": self.configured_cost_usd,
            "invocation_cost_confidence": self.invocation_cost_confidence,
            "usage_parse_error": self.usage_parse_error,
        }


@dataclass(frozen=True)
class LogPresentationDescriptor:
    """Validated display-only format and formatter profile for provider logs."""

    format: LogPresentationFormat
    profile: str = "generic"

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "format",
            validate_log_presentation_format(self.format),
        )
        object.__setattr__(
            self,
            "profile",
            normalize_log_presentation_profile(self.profile),
        )


def validate_log_presentation_format(value: object) -> LogPresentationFormat:
    if not isinstance(value, str):
        raise TypeError("log presentation format must be a string")
    if value not in _LOG_PRESENTATION_FORMATS:
        raise ValueError(f"unsupported log presentation format: {value!r}")
    return cast(LogPresentationFormat, value)


def normalize_log_presentation_profile(profile: str) -> str:
    if not isinstance(profile, str):
        raise TypeError("log presentation profile must be a string")
    normalized = profile.strip().lower()
    if not normalized:
        raise ValueError("log presentation profile must not be empty")
    if len(normalized) > _MAX_LOG_PRESENTATION_PROFILE_LENGTH:
        raise ValueError("log presentation profile is too long")
    if _LOG_PRESENTATION_PROFILE_PATTERN.fullmatch(normalized) is None:
        raise ValueError("log presentation profile contains unsafe characters")
    return normalized


def validate_log_presentation_descriptor(
    value: object,
) -> LogPresentationDescriptor:
    if isinstance(value, LogPresentationDescriptor):
        return LogPresentationDescriptor(
            format=value.format,
            profile=value.profile,
        )
    if not isinstance(value, Mapping):
        raise TypeError("log presentation descriptor must be a descriptor or mapping")

    if "format" not in value:
        raise ValueError("log presentation descriptor missing format")
    profile = value.get("profile", "generic")
    return LogPresentationDescriptor(
        format=validate_log_presentation_format(value["format"]),
        profile=normalize_log_presentation_profile(profile),
    )


class AgentInvoker(Protocol):
    """Provider-neutral invocation boundary implemented by invoker adapters."""

    async def invoke(
        self,
        config: AgentConfig,
        model: str | None,
        prompt: str,
        output_file: Path,
        cwd: Path,
        log_file: Path | None = None,
        invocation_context: InvocationContext | None = None,
    ) -> None:
        """Invoke an agent and write the output to a file.

        Raise ``RuntimeError`` for an expected invocation failure. Other
        exception types are treated as implementation defects.
        """

    def log_presentation_for(
        self,
        config: AgentConfig,
    ) -> LogPresentationDescriptor | None:
        """Return display-only log presentation metadata for an invocation."""


RuntimeLogValue = str | int | float | bool | None


@dataclass(frozen=True)
class InvocationDiagnostic:
    """Structured diagnostic emitted while an invocation is running."""

    level: LogLevel
    message: str
    operation: str
    attributes: Mapping[str, RuntimeLogValue] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "level", LogLevel(self.level))
        if self.attributes is not None:
            object.__setattr__(
                self,
                "attributes",
                MappingProxyType(dict(self.attributes)),
            )


InvocationDiagnosticSink = Callable[[InvocationDiagnostic], None]
InvocationUsageSink = Callable[[InvocationUsage], None]
ConsoleMessageSink = Callable[[str], None]
InvocationRetryReset = Callable[[], None]
InvocationRetryResetCancellation = Callable[[], None]
WorkspaceEnvironmentAppliedSink = Callable[[], None]


@dataclass(frozen=True)
class InvocationProcessEvent:
    """Validated start or exit receipt for one provider child process attempt."""

    attempt: int
    pid: int
    process_group_id: int | None
    status: InvocationProcessStatus
    returncode: int | None = None

    def __post_init__(self) -> None:
        self._validate_identity_fields()
        self._validate_lifecycle()

    def _validate_identity_fields(self) -> None:
        if positive_strict_int(self.attempt) is None:
            raise ValueError("invocation process attempt must be a positive integer")
        if positive_strict_int(self.pid) is None:
            raise ValueError("invocation process pid must be a positive integer")
        if (
            self.process_group_id is not None
            and positive_strict_int(self.process_group_id) is None
        ):
            raise ValueError(
                "invocation process group id must be a positive integer or None"
            )

    def _validate_lifecycle(self) -> None:
        if not isinstance(self.status, str) or self.status not in {"started", "exited"}:
            raise ValueError(f"unsupported invocation process status: {self.status!r}")
        if self.returncode is not None and not is_strict_int(self.returncode):
            raise ValueError(
                "invocation process return code must be an integer or None"
            )
        if self.status == "started" and self.returncode is not None:
            raise ValueError("a started invocation process cannot have a return code")
        if self.status == "exited" and self.returncode is None:
            raise ValueError("an exited invocation process requires a return code")


InvocationProcessEventSink = Callable[[InvocationProcessEvent], None]


@dataclass(frozen=True)
class InvocationSourceContext:
    """Immutable Git source identity visible to one provider invocation."""

    source_kind: InvocationSourceKind
    source_node_id: str | None
    source_commit: str
    source_tree: str
    candidate_sequence: int | None = None


@dataclass(frozen=True)
class InvocationWorktreeContract:
    """Workspace materialization contract recorded for an invocation."""

    mode: InvocationWorktreeContractMode
    schema_version: str


@dataclass(frozen=True)
class InvocationWorkspaceContext:
    """Provider-visible workspace facts passed through the invoker boundary."""

    workspace_kind: InvocationWorkspaceKind
    materialization: InvocationWorkspaceMaterialization
    logical_worktree_name: str
    cwd: Path
    invocation_source: InvocationSourceContext
    worktree_contract: InvocationWorktreeContract
    checkout_root: Path | None = None
    candidate_commit: str | None = None
    result_commit: str | None = None
    writable: bool = True
    lineage_producer: bool = False
    workspace_state_path: Path | None = None
    child_environment_required: bool = False
    child_environment_applied: bool | None = None


@dataclass(frozen=True)
class InvocationContext:
    """Runtime metadata and callbacks owned by one provider invocation."""

    node_id: str
    task_id: str
    provider: str
    role: ProviderRole
    audit_round_num: int | None = None
    round_num: int | None = None
    findings_enabled: bool = False
    diagnostics: InvocationDiagnosticSink | None = None
    usage_recorder: InvocationUsageSink | None = None
    console_message_sink: ConsoleMessageSink | None = None
    retry_reset: InvocationRetryReset | None = None
    retry_reset_canceller: InvocationRetryResetCancellation | None = None
    workspace_environment_applied_recorder: WorkspaceEnvironmentAppliedSink | None = (
        None
    )
    workspace: InvocationWorkspaceContext | None = None
    requested_reasoning: str | None = None
    attempt_num: int = 1
    process_event_sink: InvocationProcessEventSink | None = None
    check_recorder: Callable[[CheckCapture], None] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "role", ProviderRole(self.role))
        if positive_strict_int(self.attempt_num) is None:
            raise ValueError("invocation attempt number must be a positive integer")


@dataclass(frozen=True)
class CommandResult:
    """Provider process result with inline or file-backed captured streams.

    During retry evaluation, stdout_is_extracted distinguishes a successfully
    extracted answer from the provider's raw stdout protocol.
    """

    returncode: int
    stdout_text: str
    stderr_text: str
    stdout_path: Path | None = None
    stderr_path: Path | None = None
    stdout_is_extracted: bool = False

    @property
    def combined_output(self) -> str:
        return f"{self.stderr_text}\n{self.stdout_text}"

    def iter_stdout_lines(self) -> Iterator[str]:
        return _iter_stream_lines(self.stdout_path, self.stdout_text)

    def iter_stderr_lines(self) -> Iterator[str]:
        return _iter_stream_lines(self.stderr_path, self.stderr_text)

    def iter_combined_lines(self) -> Iterator[str]:
        yield from self.iter_stderr_lines()
        yield from self.iter_stdout_lines()

    def cleanup_stream_files(self) -> None:
        """Remove persisted stream capture files for this invocation result."""
        for path in (self.stdout_path, self.stderr_path):
            if path is not None:
                with suppress(OSError):
                    path.unlink(missing_ok=True)


@dataclass(frozen=True)
class UsageDecodeResult:
    """Provider-neutral result returned by one usage decoder invocation."""

    tokens: ProviderTokenUsage | None = None
    error: str | None = None
    valid_report_count: int = 0


@dataclass(frozen=True)
class OutputExtractionResult:
    """Provider-neutral machine-output extraction result."""

    output_text: str
    output_extraction_status: OutputExtractionStatus
    output_path: Path | None = None
    output_char_count: int | None = None
    owns_output_path: bool = False
    checks: CheckCapture | None = None


type UsageDecoder = Callable[[CommandResult], UsageDecodeResult]
type OutputExtractor = Callable[[CommandResult, Path | None], OutputExtractionResult]


def _iter_stream_lines(path: Path | None, inline_text: str) -> Iterator[str]:
    if path is not None and path.is_file():
        return _iter_lines_from_file(path)
    return iter(_split_nonempty_lines(inline_text))


def _iter_lines_from_file(path: Path) -> Iterator[str]:
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        while True:
            line = handle.readline()
            if not line:
                return
            yield line.rstrip("\n")


def _split_nonempty_lines(value: str) -> list[str]:
    return [line for line in value.splitlines() if line]


@dataclass(frozen=True)
class QuotaClassification:
    """Provider-neutral quota decision and optional reset evidence."""

    is_quota: bool
    reset_after_seconds: float | None
    evidence: str | None


type QuotaClassifier = Callable[
    [CommandResult, tuple[str, ...], datetime], QuotaClassification
]
type FailureClassifier = Callable[[CommandResult], InvocationFailureSummary]


@dataclass(frozen=True)
class OneShotFailureRetryPolicy:
    """Adapter-owned single retry rule for a narrowly identified failure."""

    output_contains: tuple[str, ...]
    wait_seconds: float
    reason: str
    notice_message: str


@dataclass(frozen=True)
class InvocationPlan:
    """Complete provider-neutral command plan consumed by runtime execution."""

    cmd: list[str]
    stdin_data: bytes | None
    structured_output_file: Path | None
    output_extractor: OutputExtractor | None
    usage_decoder: UsageDecoder | None
    quota_classifier: QuotaClassifier
    failure_classifier: FailureClassifier
    log_header: bytes
    one_shot_failure_retry: OneShotFailureRetryPolicy | None = None
    supports_output_idle_timeout: bool = True


@dataclass(frozen=True)
class ChildProcessEnvironment:
    """Explicit child environment additions and removals."""

    set: Mapping[str, str]
    unset: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "set", MappingProxyType(dict(self.set)))
        object.__setattr__(self, "unset", tuple(self.unset))


@dataclass(frozen=True)
class InvokerWorkspaceSupport:
    """Declared ability to honor managed-workspace invocation requirements."""

    supported: bool
    launch_mode: InvokerWorkspaceLaunchMode | None
    honors_cwd: bool
    controlled_child_environment: bool

    @classmethod
    def unsupported(cls) -> InvokerWorkspaceSupport:
        return cls(
            supported=False,
            launch_mode=None,
            honors_cwd=False,
            controlled_child_environment=False,
        )

    def as_dict(self) -> JsonObject:
        return {
            "controlled_child_environment": self.controlled_child_environment,
            "honors_cwd": self.honors_cwd,
            "launch_mode": self.launch_mode,
            "supported": self.supported,
        }


@dataclass(frozen=True)
class InvokerAdapterCapabilities:
    """Capability metadata published by an invoker adapter."""

    workspace: InvokerWorkspaceSupport

    @classmethod
    def workspace_supported(
        cls,
        launch_mode: InvokerWorkspaceLaunchMode,
        controlled_child_environment: bool,
    ) -> InvokerAdapterCapabilities:
        return cls(
            workspace=InvokerWorkspaceSupport(
                supported=True,
                launch_mode=launch_mode,
                honors_cwd=True,
                controlled_child_environment=controlled_child_environment,
            )
        )

    @classmethod
    def unsupported(cls) -> InvokerAdapterCapabilities:
        return cls(workspace=InvokerWorkspaceSupport.unsupported())

    def as_dict(self) -> JsonObject:
        return {"workspace": self.workspace.as_dict()}


class CommandRunner(Protocol):
    """Async child-process transport used by the runtime invocation loop."""

    async def __call__(
        self,
        cmd: list[str],
        stdin_data: bytes | None,
        log_file: Path | None,
        append_log: bool,
        log_header: bytes | None,
        cwd: Path,
        invocation_context: InvocationContext | None,
        idle_timeout_seconds: float | None,
        child_environment: ChildProcessEnvironment | None = None,
    ) -> CommandResult: ...

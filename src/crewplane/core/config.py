import re
from pathlib import Path
from typing import Annotated, Final, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    FiniteFloat,
    StrictBool,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from yaml import YAMLError

from crewplane.architecture.contracts import (
    JsonObject,
    PromptTransport,
    ProviderKind,
    TmuxUiOptions,
)
from crewplane.architecture.contracts.invocation import TOKEN_BUCKETS
from crewplane.version import SCHEMA_VERSION

from .agent_environment import validate_agent_environment
from .config_errors import model_error_message, yaml_error_message
from .provider_names import normalize_provider_name
from .state_paths import project_root_from_config_path
from .token_budget import TokenBudgetSettings
from .workflow.keywords import (
    ALLOWED_SEQUENTIAL_CONSENSUS_POLICIES,
    ALLOWED_SEQUENTIAL_CONSENSUS_POLICY_SET,
    SequentialConsensusPolicy,
    validate_exact_keyword,
)
from .workspace.settings import WorkspaceSettings
from .yaml_loader import load_yaml_unique

ALLOWED_PROMPT_TRANSPORTS: Final = ("stdin", "argv")
ALLOWED_PROMPT_TRANSPORT_SET: Final = set(ALLOWED_PROMPT_TRANSPORTS)

# Default policy: do not wall-clock kill active provider CLIs. The idle timeout
# remains the default safety guard for quiet/stalled processes; set this value
# only when the deployment needs an absolute per-attempt cap.
DEFAULT_INVOCATION_TIMEOUT_SECONDS: Final[float | None] = None
DEFAULT_INVOCATION_IDLE_TIMEOUT_SECONDS: Final = 1800.0


def _validate_command_token(value: str | None, field_name: str) -> str | None:
    if value is not None and not value.strip():
        raise ValueError(f"{field_name} cannot be blank")
    return value


def validate_provider_identifier(value: object) -> str:
    """Validate provider identity without changing authored spelling."""
    if not isinstance(value, str) or re.fullmatch(r"[a-z][a-z0-9_-]*", value) is None:
        raise ValueError("provider_kind must match [a-z][a-z0-9_-]*")
    return value


ProviderIdentifier = Annotated[str, BeforeValidator(validate_provider_identifier)]


class TokenPricing(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input: FiniteFloat | None = Field(default=None, ge=0)
    cached_input: FiniteFloat | None = Field(default=None, ge=0)
    cache_write: FiniteFloat | None = Field(default=None, ge=0)
    output: FiniteFloat | None = Field(default=None, ge=0)
    reasoning: FiniteFloat | None = Field(default=None, ge=0)
    total: FiniteFloat | None = Field(default=None, ge=0)

    @field_validator("total")
    @classmethod
    def _validate_total_exclusivity(
        cls, value: float | None, info: ValidationInfo
    ) -> float | None:
        if value is None:
            return value
        sibling_keys = tuple(bucket for bucket in TOKEN_BUCKETS if bucket != "total")
        configured_siblings = [
            key for key in sibling_keys if info.data.get(key) is not None
        ]
        if configured_siblings:
            joined = ", ".join(configured_siblings)
            raise ValueError(
                "pricing.total cannot be combined with bucket-specific pricing: "
                f"{joined}"
            )
        return value

    def configured_buckets(self) -> tuple[str, ...]:
        return tuple(
            bucket for bucket in TOKEN_BUCKETS if getattr(self, bucket) is not None
        )

    def as_dict(self) -> dict[str, float | None]:
        return {bucket: getattr(self, bucket) for bucket in TOKEN_BUCKETS}


class AgentConfig(BaseModel):
    """Per-provider CLI invocation settings."""

    model_config = ConfigDict(extra="forbid")

    cli_cmd: list[str]
    environment: dict[str, str] = Field(default_factory=dict)
    provider_kind: ProviderIdentifier = ProviderKind.GENERIC.value
    default_model: str | None = None

    model_arg: str | None = "--model"
    prompt_transport: PromptTransport = "stdin"
    prompt_transport_arg: str | None = None
    extra_args: list[str] = Field(default_factory=list)
    max_retries: int = Field(default=0, ge=0)
    retry_delay_seconds: FiniteFloat = Field(default=300.0, ge=0)
    retry_on_exit_codes: list[int] = Field(default_factory=list)
    retry_on_stderr_contains: list[str] = Field(default_factory=list)
    retry_on_output_contains: list[str] = Field(default_factory=list)
    quota_reached_on_contains: list[str] = Field(default_factory=list)
    quota_reached_retry_delay_seconds: FiniteFloat = Field(default=300.0, ge=0)
    quota_reset_sleep_floor_seconds: FiniteFloat = Field(default=5.0, ge=0)
    quota_retry_max_wait_seconds: FiniteFloat | None = Field(default=None, gt=0)
    quota_retry_max_attempts: int | None = Field(default=None, ge=1)
    # A finite wall-clock timeout cancels and reaps the provider process.
    invocation_timeout_seconds: FiniteFloat | None = DEFAULT_INVOCATION_TIMEOUT_SECONDS
    invocation_idle_timeout_seconds: FiniteFloat | None = (
        DEFAULT_INVOCATION_IDLE_TIMEOUT_SECONDS
    )
    pricing: "TokenPricing" = Field(default_factory=lambda: TokenPricing())

    @field_validator("cli_cmd")
    @classmethod
    def _validate_cli_cmd(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("cli_cmd must contain at least one token")
        if any(not token.strip() for token in value):
            raise ValueError("cli_cmd cannot contain blank tokens")
        return value

    @field_validator("prompt_transport", mode="before")
    @classmethod
    def _validate_prompt_transport(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        normalized = value.strip().lower()
        if normalized not in ALLOWED_PROMPT_TRANSPORT_SET:
            raise ValueError(
                "prompt_transport must be one of: "
                f"{', '.join(ALLOWED_PROMPT_TRANSPORTS)}"
            )
        return normalized

    @field_validator("model_arg", "prompt_transport_arg")
    @classmethod
    def _validate_optional_command_token(cls, value: str | None) -> str | None:
        return _validate_command_token(value, "command argument")

    @model_validator(mode="after")
    def _validate_prompt_transport_arg(self) -> Self:
        if self.prompt_transport == "argv" and self.prompt_transport_arg is None:
            raise ValueError(
                "prompt_transport_arg is required when prompt_transport is argv"
            )
        if self.prompt_transport == "stdin" and self.prompt_transport_arg == "":
            raise ValueError("prompt_transport_arg cannot be blank")
        return self

    @field_validator("extra_args")
    @classmethod
    def _validate_extra_args(cls, value: list[str]) -> list[str]:
        if any(not token.strip() for token in value):
            raise ValueError("extra_args cannot contain blank tokens")
        return value

    @field_validator("retry_on_exit_codes")
    @classmethod
    def _validate_exit_codes(cls, value: list[int]) -> list[int]:
        for code in value:
            if not 0 <= code <= 255:
                raise ValueError("exit codes must be between 0 and 255")
        return value

    @field_validator(
        "invocation_timeout_seconds",
        "invocation_idle_timeout_seconds",
    )
    @classmethod
    def _validate_invocation_timeout(cls, value: float | None) -> float | None:
        if value is not None and value <= 0:
            raise ValueError("invocation timeout values must be greater than 0")
        return value

    @field_validator("environment")
    @classmethod
    def validate_environment(cls, value: dict[str, str]) -> dict[str, str]:
        return validate_agent_environment(value)

    def get_command(self) -> list[str]:
        return list(self.cli_cmd)


class IntegrationSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    implementation: str
    options: JsonObject = Field(default_factory=dict)

    @field_validator("implementation", mode="before")
    @classmethod
    def _validate_implementation(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        normalized = value.strip()
        if not normalized:
            raise ValueError("implementation must be a non-empty string")
        return normalized


class IntegrationsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    invoker: IntegrationSpec = Field(
        default_factory=lambda: IntegrationSpec(implementation="cli")
    )
    ui: IntegrationSpec = Field(
        default_factory=lambda: IntegrationSpec(
            implementation="tmux",
            options={
                "auto_close_session": TmuxUiOptions.auto_close_session,
                "quiet_after_seconds": TmuxUiOptions.quiet_after_seconds,
            },
        )
    )
    artifacts: IntegrationSpec = Field(
        default_factory=lambda: IntegrationSpec(
            implementation="filesystem",
            options={"log_cli_output": True},
        )
    )


class FileAccessSettings(BaseModel):
    """Core-owned authorization policy for authored file references."""

    model_config = ConfigDict(extra="forbid")

    allowed_template_paths: list[str] = Field(default_factory=list)

    @field_validator("allowed_template_paths")
    @classmethod
    def _validate_allowed_template_paths(
        cls, value: list[str], info: ValidationInfo
    ) -> list[str]:
        project_root = info.context.get("project_root") if info.context else None
        normalized: list[str] = []
        for raw_path in value:
            if not raw_path.strip():
                raise ValueError("allowed_template_paths cannot contain blank paths")
            path = Path(raw_path).expanduser()
            if not path.is_absolute() and project_root is not None:
                path = project_root / path
            normalized.append(path.resolve(strict=False).as_posix())
        return normalized


class MemorySettings(BaseModel):
    """Project-local recall and explicit post-run learning policy."""

    model_config = ConfigDict(extra="forbid")

    learn: StrictBool = True
    extractor: str | None = None
    max_records: int = Field(default=5, strict=True, gt=0)
    max_chars: int = Field(default=8000, strict=True, gt=0)
    extraction_timeout_seconds: FiniteFloat = Field(default=120.0, strict=True, gt=0)

    @field_validator("extractor", mode="before")
    @classmethod
    def _validate_extractor(cls, value: object) -> object:
        if value is None:
            return None
        return normalize_provider_name(value, "memory extractor")


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace: WorkspaceSettings = Field(default_factory=WorkspaceSettings)
    log_level: str = "info"
    sequential_consensus_on_exhaustion: SequentialConsensusPolicy = "continue"
    max_audit_rounds: int = Field(default=5, ge=1)
    max_expanded_nodes: int = Field(default=10_000, strict=True, gt=0)
    max_concurrent_nodes: int | None = Field(default=None, ge=1)
    max_parallel_invocations: int | None = Field(default=None, ge=1)
    token_budget: TokenBudgetSettings = Field(default_factory=TokenBudgetSettings)
    file_access: FileAccessSettings = Field(default_factory=FileAccessSettings)
    integrations: IntegrationsConfig = Field(default_factory=IntegrationsConfig)
    memory: MemorySettings = Field(default_factory=MemorySettings)

    @field_validator("sequential_consensus_on_exhaustion", mode="before")
    @classmethod
    def _validate_sequential_consensus_on_exhaustion(cls, value: object) -> object:
        return validate_exact_keyword(
            value,
            field_name="sequential_consensus_on_exhaustion",
            allowed_values=ALLOWED_SEQUENTIAL_CONSENSUS_POLICIES,
            allowed_value_set=ALLOWED_SEQUENTIAL_CONSENSUS_POLICY_SET,
        )


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: str
    agents: dict[str, AgentConfig]
    settings: Settings = Field(default_factory=Settings)

    @field_validator("agents", mode="before")
    @classmethod
    def _validate_agent_names(cls, value: object) -> object:
        if not isinstance(value, dict):
            return value
        normalized_agents: dict[str, object] = {}
        for raw_name, agent_config in value.items():
            if not isinstance(raw_name, str):
                raise ValueError("agent names must be strings")
            normalized_name = normalize_provider_name(raw_name, "agent name")
            if not isinstance(normalized_name, str):
                raise ValueError("agent names must be strings")
            if normalized_name in normalized_agents:
                raise ValueError(
                    f"Duplicate agent name after trimming: '{normalized_name}'"
                )
            normalized_agents[normalized_name] = agent_config
        return normalized_agents

    @field_validator("version")
    @classmethod
    def _validate_config_version(cls, value: str) -> str:
        if value != SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported config version '{value}'. "
                f"Expected '{SCHEMA_VERSION}'. "
                "Run 'crewplane init' to regenerate config files."
            )
        return value


def load_config(path: Path) -> Config:
    """Load a config file from YAML."""

    try:
        data = load_yaml_unique(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Config file must contain a YAML object.")
        return Config.model_validate(
            data, context={"project_root": project_root_from_config_path(path)}
        )
    except ValidationError as error:
        raise ValueError(model_error_message(error, Config)) from None
    except YAMLError as error:
        raise ValueError(yaml_error_message(error)) from None


def require_memory_extractor(config: Config) -> str:
    """Resolve an explicitly configured extractor when learning is requested."""
    extractor = config.settings.memory.extractor
    if extractor is None:
        raise ValueError(
            "Memory learning requires settings.memory.extractor to name a configured "
            "agent; set settings.memory.learn: false for recall-only operation."
        )
    if extractor not in config.agents:
        raise ValueError(f"Memory extractor '{extractor}' is not a configured agent.")
    return extractor

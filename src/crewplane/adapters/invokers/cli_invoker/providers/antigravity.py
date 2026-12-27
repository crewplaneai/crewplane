"""Validate and build a single headless Antigravity turn."""

import json

from crewplane.architecture.contracts import ProviderKind

from ..capability import CliCommand, CliInvocationRequest, CliProviderCapability
from ..commands import build_standard_command
from .antigravity_events import (
    classify_antigravity_failure,
    classify_antigravity_quota,
    decode_antigravity_usage,
    extract_antigravity_output,
)

_STREAM_ARGS = (
    "--input-format",
    "stream-json",
    "--output-format",
    "stream-json",
    "--disable-slash-commands",
)


def validate_antigravity_request(request: CliInvocationRequest) -> None:
    """Reject conflicting transport, session and selection arguments before launch."""
    config = request.config
    if len(config.cli_cmd) != 1:
        raise ValueError("Antigravity cli_cmd requires exactly one executable")
    _validate_value("cli_cmd", config.cli_cmd[0])
    if config.prompt_transport != "stdin" or config.prompt_transport_arg is not None:
        raise ValueError("Antigravity requires stdin without prompt_transport_arg")
    if request.model is not None:
        _validate_value("model", request.model)
    if request.requested_reasoning is not None:
        _validate_value("reasoning", request.requested_reasoning)
    _validate_extra_args(config.extra_args)


def _validate_value(name: str, value: str) -> None:
    if (
        not value
        or value != value.strip()
        or value.startswith("-")
        or not value.isprintable()
    ):
        raise ValueError(
            f"Antigravity {name} requires a nonblank value without flags or control characters"
        )


def _validate_extra_args(args: list[str]) -> None:
    remaining = iter(args)
    seen: set[str] = set()
    for token in remaining:
        flag, equals, value = token.partition("=")
        if flag not in {"--agent", "--mode", "--sandbox"}:
            raise ValueError(
                f"Unsupported Antigravity extra_args option {flag!r}. "
                "Use only --agent, --mode or --sandbox. Set model and reasoning in the workflow."
            )
        if flag in seen:
            raise ValueError(f"Duplicate Antigravity option {flag}")
        seen.add(flag)
        if flag == "--sandbox":
            if equals and value not in {"true", "false"}:
                raise ValueError("Antigravity --sandbox accepts only true or false")
            continue
        if not equals:
            value = next(remaining, "")
        _validate_value(flag, value)
        if flag == "--mode" and value not in {"accept-edits", "auto", "plan"}:
            raise ValueError("Antigravity --mode requires accept-edits, auto or plan")


def build_antigravity_command(request: CliInvocationRequest, prompt: str) -> CliCommand:
    """Encode the rendered prompt literally and leave permission policy to agy."""
    reasoning_args = (
        ()
        if request.requested_reasoning is None
        else ("--effort", request.requested_reasoning)
    )
    event = {"event": "user", "message": {"content": prompt}}
    line = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
    return build_standard_command(request, line + "\n", _STREAM_ARGS, reasoning_args)


ANTIGRAVITY = CliProviderCapability(
    provider_kind=ProviderKind.ANTIGRAVITY,
    validate_request=validate_antigravity_request,
    build_command=build_antigravity_command,
    output_extractor=extract_antigravity_output,
    usage_decoder=decode_antigravity_usage,
    quota_classifier=classify_antigravity_quota,
    failure_classifier=classify_antigravity_failure,
    log_presentation_format="json_lines",
)

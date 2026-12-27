"""Interpret Antigravity stream-json captures without retaining turn state."""

import json
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Never

from crewplane.architecture.contracts import (
    CommandResult,
    OutputExtractionResult,
    ProviderTokenUsage,
    QuotaClassification,
    UsageDecodeResult,
)
from crewplane.architecture.contracts.invocation_failures import (
    FailureSource,
    InvocationFailureSummary,
)
from crewplane.core.value_checks import is_nonnegative_int

from ..streaming import malformed_output, missing_output

_MAX_MESSAGE = 2000


def _invalid_constant(value: str) -> Never:
    raise ValueError(f"Invalid JSON number {value}")


def _terminal_result(result: CommandResult) -> dict[str, object] | None:
    terminal = None
    for line in result.iter_stdout_lines():
        if not line.strip():
            continue
        if terminal is not None:
            raise ValueError("Unexpected event after Antigravity result")
        event = json.loads(line, parse_constant=_invalid_constant)
        if not isinstance(event, dict) or not isinstance(event.get("event"), str):
            raise ValueError("Invalid Antigravity event")
        if event["event"] == "result":
            terminal = event.get("result")
            if not isinstance(terminal, dict) or not isinstance(
                terminal.get("status"), str
            ):
                raise ValueError("Invalid Antigravity result")
    return terminal


def _failed(terminal: dict[str, object]) -> bool:
    return (
        terminal["status"] != "SUCCESS"
        or "finished_reason" in terminal
        or "error" in terminal
    )


def extract_antigravity_output(
    result: CommandResult,
    structured_output_file: Path | None,  # noqa: ARG001 - stream-only extractor
) -> OutputExtractionResult:
    """Publish only a complete answer, preserving the provider's exact text."""
    try:
        terminal = _terminal_result(result)
    except (ValueError, RecursionError):
        return malformed_output()
    return _extract_terminal(terminal, result.returncode)


def _extract_terminal(
    terminal: dict[str, object] | None, returncode: int
) -> OutputExtractionResult:
    if terminal is None:
        return missing_output()
    if returncode or _failed(terminal):
        return OutputExtractionResult("", "provider_error")
    response = terminal.get("response")
    if not isinstance(response, str):
        return malformed_output()
    if not response.strip():
        return missing_output()
    return OutputExtractionResult(response, "success")


def _counter(usage: dict[str, object], name: str) -> int | None:
    if name not in usage:
        return None
    value = usage[name]
    if not is_nonnegative_int(value):
        raise ValueError(f"Invalid Antigravity usage counter {name}")
    return value


def decode_antigravity_usage(result: CommandResult) -> UsageDecodeResult:
    """Read the cumulative turn totals independently of response publication."""
    try:
        terminal = _terminal_result(result)
    except (ValueError, RecursionError):
        return UsageDecodeResult(error="Malformed Antigravity event stream")
    if terminal is None or "usage" not in terminal:
        return UsageDecodeResult()
    usage = terminal["usage"]
    if not isinstance(usage, dict):
        return UsageDecodeResult(error="Invalid Antigravity usage object")
    try:
        input_tokens = _counter(usage, "input_tokens")
        cached_input = _counter(usage, "cache_read_tokens")
        # agy reports uncached input. Crewplane prices cache reads as a subset of input.
        if input_tokens is not None and cached_input is not None:
            input_tokens += cached_input
        tokens = ProviderTokenUsage(
            input=input_tokens,
            cached_input=cached_input,
            output=_counter(usage, "output_tokens"),
            reasoning=_counter(usage, "thinking_tokens"),
            total=_counter(usage, "total_tokens"),
        )
    except ValueError as exc:
        return UsageDecodeResult(error=str(exc))
    if not tokens.has_any_value():
        return UsageDecodeResult()
    return UsageDecodeResult(tokens=tokens, valid_report_count=1)


def _diagnostic_terminal(result: CommandResult) -> dict[str, object] | None:
    if result.stdout_is_extracted:
        return None
    try:
        return _terminal_result(result)
    except (ValueError, RecursionError):
        return None


def _failure_diagnostics(
    result: CommandResult, terminal: dict[str, object] | None
) -> Iterator[tuple[FailureSource, str]]:
    generic_reason = ""
    if terminal is not None:
        error = terminal.get("error")
        if isinstance(error, str) and error.strip():
            yield "stdout_json", error.strip()
        reason = terminal.get("finished_reason")
        if isinstance(reason, str):
            reason = reason.strip()
            if reason.casefold() == "error":
                generic_reason = reason
            elif reason:
                yield "stdout_json", reason
    for line in result.iter_stderr_lines():
        if line.strip():
            yield "stderr_text", line.strip()
    if generic_reason:
        yield "stdout_json", generic_reason
    if terminal is not None:
        status = terminal["status"]
        if isinstance(status, str) and status.strip() and status != "SUCCESS":
            yield "stdout_json", status.strip()


def classify_antigravity_quota(
    result: CommandResult,
    patterns: tuple[str, ...],
    now: datetime,  # noqa: ARG001 - no reset inference
) -> QuotaClassification:
    """Match only configured hints against failed turns or process diagnostics."""
    hints = tuple(pattern.casefold() for pattern in patterns if pattern.strip())
    no_quota = QuotaClassification(False, None, None)
    if not hints or result.stdout_is_extracted:
        return no_quota
    terminal = _diagnostic_terminal(result)
    extraction = _extract_terminal(terminal, result.returncode)
    if extraction.output_extraction_status == "success":
        return no_quota
    for _, message in _failure_diagnostics(result, terminal):  # noqa: B007
        normalized = message.casefold()
        if any(hint in normalized for hint in hints):
            return QuotaClassification(True, None, message[:_MAX_MESSAGE])
    return no_quota


def classify_antigravity_failure(result: CommandResult) -> InvocationFailureSummary:
    """Keep tool output and response contents out of the failure summary."""
    if result.stdout_is_extracted:
        fallback = "Antigravity completed the turn without diagnostics"
    elif result.returncode:
        fallback = f"Antigravity exited with status {result.returncode}"
    else:
        fallback = "Antigravity returned an incomplete turn"
    diagnostics = _failure_diagnostics(result, _diagnostic_terminal(result))
    source, message = next(diagnostics, ("none", fallback))
    condensed = len(message) > _MAX_MESSAGE
    message = message[:_MAX_MESSAGE]
    if source == "stderr_text":
        for next_source, line in diagnostics:
            if next_source != "stderr_text":
                break
            message = f"{message}\n{line[:_MAX_MESSAGE]}"
            condensed = condensed or len(message) > _MAX_MESSAGE
            message = message[-_MAX_MESSAGE:]
    return InvocationFailureSummary(
        kind="provider_error",
        phase="unknown",
        source=source,
        message=message,
        advice="Check the configured retry conditions and the invocation log."
        if result.stdout_is_extracted
        else "Check agy login --status, the selected model and effort, and the invocation log.",
        condensed=condensed,
    )

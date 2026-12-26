from __future__ import annotations

from asyncio import CancelledError, create_task, sleep, to_thread
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import assert_never

from crewplane.architecture.contracts import (
    ChildProcessEnvironment,
    CommandResult,
    CommandRunner,
    InvocationContext,
    InvocationPlan,
    LogLevel,
    UsageDecodeResult,
)
from crewplane.architecture.contracts.invocation_failures import (
    InvocationFailureError,
    InvocationFailureSummary,
)
from crewplane.core.config import AgentConfig

from ..failures import (
    build_adapter_invocation_failure_error,
    build_output_extraction_failure_error,
    build_quota_failure_error,
)
from ..process.session import wait_for_owned_task
from ..usage import InvocationUsageAccumulator
from .attempt_decisions import select_attempt_transition
from .command import (
    prepare_runtime_for_attempt,
    run_invocation_attempt,
)
from .command_lifecycle import command_io_result
from .output import (
    build_invocation_attempt_result,
    cleanup_extracted_invocation_output,
    cleanup_structured_output_file,
    write_extracted_invocation_output,
)
from .retry_reset import reset_before_retry
from .state import (
    ContinueAttemptTransition,
    ExtractedInvocationOutput,
    FinalizeSuccessAttemptTransition,
    InvocationAttemptResult,
    InvocationAttemptTransition,
    InvocationRetryCursor,
    InvocationUsageState,
    RaiseFailedExitAttemptTransition,
    RaiseOutputExtractionFailureAttemptTransition,
    RaiseQuotaFailureAttemptTransition,
    RaiseRetryExhaustedAttemptTransition,
    SleepAndRetryAttemptTransition,
)
from .telemetry import (
    emit_invocation_diagnostic,
    emit_notice,
    record_transition_outputs,
    record_usage_from_state_once,
)


@dataclass(frozen=True)
class _InvocationLoopContext:
    config: AgentConfig
    plan: InvocationPlan
    output_file: Path
    log_file: Path | None
    cwd: Path
    invocation_context: InvocationContext | None
    command_runner: CommandRunner
    idle_timeout_seconds: float | None
    child_environment: ChildProcessEnvironment | None


@dataclass
class _InvocationLoopState:
    usage_state: InvocationUsageState
    cursor: InvocationRetryCursor
    attempt: int = 0
    quota_retry_wait_seconds: float = 0.0
    last_non_quota_failure: InvocationFailureSummary | None = None

    @property
    def built_in_retry_used(self) -> bool:
        return self.attempt > self.cursor.retry_count + self.cursor.quota_retry_count


async def run_invocation_loop(
    config: AgentConfig,
    prompt: str,
    output_file: Path,
    log_file: Path | None,
    cwd: Path,
    invocation_context: InvocationContext | None,
    command_runner: CommandRunner,
    plan: InvocationPlan,
    child_environment: ChildProcessEnvironment | None = None,
) -> None:
    """Run provider attempts through a terminal outcome and release their resources."""

    try:
        state = _InvocationLoopState(
            usage_state=InvocationUsageState(
                accumulator=InvocationUsageAccumulator(prompt)
            ),
            cursor=InvocationRetryCursor(
                retry_count=0,
                quota_retry_count=0,
                quota_retry_started_at=None,
            ),
        )
        context = _InvocationLoopContext(
            config=config,
            plan=plan,
            output_file=output_file,
            log_file=log_file,
            cwd=cwd,
            invocation_context=invocation_context,
            command_runner=command_runner,
            idle_timeout_seconds=_resolve_output_idle_timeout(
                config, plan, invocation_context
            ),
            child_environment=child_environment,
        )

        try:
            while True:
                retry = await _run_attempt_cycle(context, state)
                if retry is None:
                    return
                _advance_retry_state(state, retry)
        except CancelledError:
            raise
        except Exception:
            record_usage_from_state_once(invocation_context, config, state.usage_state)
            raise
    finally:
        cleanup_structured_output_file(plan.structured_output_file)


async def _run_attempt_cycle(
    context: _InvocationLoopContext,
    state: _InvocationLoopState,
) -> SleepAndRetryAttemptTransition | None:
    result = await _run_attempt_command(context, state)
    attempt_result: InvocationAttemptResult | None = None
    transition: InvocationAttemptTransition | None = None
    try:
        state.usage_state.accumulator.record_provider_usage(
            _decode_provider_usage(context.plan, result)
        )
        with _preserve_failed_exit(context, result):
            attempt_result = build_invocation_attempt_result(context.plan, result)
            transition = select_attempt_transition(
                config=context.config,
                plan=context.plan,
                attempt_result=attempt_result,
                cursor=state.cursor,
                quota_retry_wait_seconds=state.quota_retry_wait_seconds,
                built_in_retry_used=state.built_in_retry_used,
            )
        _remember_non_quota_failure(context, state, attempt_result, transition)
        return await _execute_transition_action(
            transition, context, attempt_result, state
        )
    finally:
        if attempt_result is not None:
            cleanup_extracted_invocation_output(attempt_result.extracted_output)
        if transition is not None:
            _cleanup_transition_extracted_output(transition)
        result.cleanup_stream_files()


async def _run_attempt_command(
    context: _InvocationLoopContext,
    state: _InvocationLoopState,
) -> CommandResult:
    preparation = create_task(to_thread(prepare_runtime_for_attempt, context.plan))
    cancellation = await wait_for_owned_task(preparation)
    command_io_result(preparation, cancellation)
    if cancellation is not None:
        raise cancellation
    state.usage_state.accumulator.record_attempt_start()
    return await run_invocation_attempt(
        plan=context.plan,
        command_runner=context.command_runner,
        log_file=context.log_file,
        attempt=state.attempt,
        cwd=context.cwd,
        invocation_context=context.invocation_context,
        timeout_seconds=context.config.invocation_timeout_seconds,
        idle_timeout_seconds=context.idle_timeout_seconds,
        child_environment=context.child_environment,
    )


def _remember_non_quota_failure(
    context: _InvocationLoopContext,
    state: _InvocationLoopState,
    attempt_result: InvocationAttemptResult,
    transition: InvocationAttemptTransition,
) -> None:
    if not _is_non_quota_retry(transition):
        return
    failure_summary = _classify_failure(context, attempt_result.result)
    if failure_summary.kind != "quota_or_rate_limit":
        state.last_non_quota_failure = failure_summary


def _classify_failure(
    context: _InvocationLoopContext, result: CommandResult
) -> InvocationFailureSummary:
    with _preserve_failed_exit(context, result):
        return context.plan.failure_classifier(result)


@contextmanager
def _preserve_failed_exit(
    context: _InvocationLoopContext, result: CommandResult
) -> Iterator[None]:
    """Keep a failed command's exit code even if the adapter cannot classify it."""
    try:
        yield
    except RuntimeError as exc:
        if not result.returncode:
            raise
        raise build_adapter_invocation_failure_error(
            "Provider diagnostic unavailable.",
            context.log_file,
            result.returncode,
            exc.summary if isinstance(exc, InvocationFailureError) else None,
        ) from exc


def _is_non_quota_retry(transition: InvocationAttemptTransition) -> bool:
    return (
        isinstance(transition, SleepAndRetryAttemptTransition)
        and transition.notice is not None
        and transition.notice.operation != "quota_retry_scheduled"
    )


def _advance_retry_state(
    state: _InvocationLoopState,
    retry: SleepAndRetryAttemptTransition,
) -> None:
    next_cursor = retry.cursor()
    if next_cursor.quota_retry_count > state.cursor.quota_retry_count:
        state.quota_retry_wait_seconds += retry.retry_delay_seconds
    state.attempt += 1
    state.cursor = next_cursor


def _resolve_output_idle_timeout(
    config: AgentConfig,
    plan: InvocationPlan,
    invocation_context: InvocationContext | None,
) -> float | None:
    configured_timeout = config.invocation_idle_timeout_seconds
    if configured_timeout is None or plan.supports_output_idle_timeout:
        return configured_timeout
    if "invocation_idle_timeout_seconds" in config.model_fields_set:
        emit_invocation_diagnostic(
            invocation_context,
            level=LogLevel.WARNING,
            message=(
                "Configured output-idle timeout cannot be enforced because this "
                "invocation emits output only after completion; continuing without an "
                "output-idle timeout. Configure invocation_timeout_seconds for a hard "
                "wall-clock limit."
            ),
            operation="invocation_idle_timeout_unavailable",
            attributes={"configured_idle_timeout_seconds": configured_timeout},
        )
    return None


def _decode_provider_usage(
    plan: InvocationPlan,
    result: CommandResult,
) -> UsageDecodeResult:
    if plan.usage_decoder is None:
        return UsageDecodeResult()
    try:
        return plan.usage_decoder(result)
    except Exception as exc:
        message = str(exc).strip() or exc.__class__.__name__
        return UsageDecodeResult(error=f"Provider usage decoding failed: {message}")


async def _execute_transition_action(
    transition: InvocationAttemptTransition,
    context: _InvocationLoopContext,
    attempt_result: InvocationAttemptResult,
    state: _InvocationLoopState,
) -> SleepAndRetryAttemptTransition | None:
    plan = context.plan
    invocation_context = context.invocation_context
    if isinstance(transition, ContinueAttemptTransition):
        raise RuntimeError("Invocation loop cannot execute a continue transition.")
    record_transition_outputs(transition, state.usage_state, invocation_context)
    match transition:
        case SleepAndRetryAttemptTransition(retry_delay_seconds=retry_delay_seconds):
            emit_notice(invocation_context, transition.notice)
            await reset_before_retry(invocation_context)
            await sleep(retry_delay_seconds)
            return transition
        case FinalizeSuccessAttemptTransition(extracted_output=extracted_output):
            _finalize_successful_invocation(
                output_file=context.output_file,
                extracted_output=extracted_output,
                invocation_context=invocation_context,
                config=context.config,
                usage_state=state.usage_state,
            )
            checks = extracted_output.result.checks
            if checks and invocation_context and invocation_context.check_recorder:
                invocation_context.check_recorder(checks.at_attempt(state.attempt + 1))
            return None
        case RaiseRetryExhaustedAttemptTransition(retry_count=retry_count):
            raise InvocationFailureError(
                f"Command output matched retry conditions after {retry_count} retries",
                _classify_failure(context, attempt_result.result),
                context.log_file,
                returncode=attempt_result.result.returncode,
            )
        case RaiseFailedExitAttemptTransition():
            raise InvocationFailureError(
                f"Exit code {attempt_result.result.returncode}",
                _classify_failure(context, attempt_result.result),
                context.log_file,
                returncode=attempt_result.result.returncode,
            )
        case RaiseQuotaFailureAttemptTransition(message=message):
            raise build_quota_failure_error(
                message,
                _classify_failure(context, attempt_result.result),
                attempt_result.result.returncode,
                state.last_non_quota_failure,
            )
        case RaiseOutputExtractionFailureAttemptTransition(
            extracted_output=extracted_output
        ):
            raise build_output_extraction_failure_error(
                plan.cmd[0],
                extracted_output.result.output_extraction_status,
            )
        case _:
            assert_never(transition)


def _cleanup_transition_extracted_output(
    transition: InvocationAttemptTransition,
) -> None:
    match transition:
        case (
            FinalizeSuccessAttemptTransition(extracted_output=extracted_output)
            | SleepAndRetryAttemptTransition(extracted_output=extracted_output)
            | RaiseRetryExhaustedAttemptTransition(extracted_output=extracted_output)
            | RaiseOutputExtractionFailureAttemptTransition(
                extracted_output=extracted_output
            )
        ):
            cleanup_extracted_invocation_output(extracted_output)
        case (
            ContinueAttemptTransition()
            | RaiseFailedExitAttemptTransition()
            | RaiseQuotaFailureAttemptTransition()
        ):
            return
        case _:
            assert_never(transition)


def _finalize_successful_invocation(
    output_file: Path,
    extracted_output: ExtractedInvocationOutput,
    invocation_context: InvocationContext | None,
    config: AgentConfig,
    usage_state: InvocationUsageState,
) -> None:
    write_extracted_invocation_output(extracted_output, output_file)
    record_usage_from_state_once(invocation_context, config, usage_state)

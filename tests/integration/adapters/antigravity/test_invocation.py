import asyncio
import json
import os

import pytest

from crewplane.adapters.invokers.cli import CliInvokerAdapter
from crewplane.architecture.contracts import InvocationContext
from crewplane.architecture.contracts.invocation_failures import InvocationFailureError
from scripts.validation_policy import load_policy
from tests.helpers.antigravity import calls, configured_provider
from tests.helpers.cli_provider import wait_for_receipt
from tests.helpers.platforms import requires_posix

pytestmark = requires_posix


@pytest.fixture
def provider(tmp_path):
    config = configured_provider(tmp_path)
    return config.agents["local"], CliInvokerAdapter().create_invoker(config)


def invoke(provider, root, prompt="work", name="answer", context=None):
    agent, invoker = provider
    return invoker.invoke(
        agent,
        "workflow-slug",
        prompt,
        root / name,
        root,
        log_file=root / f"{name}.log",
        invocation_context=context,
    )


def test_real_pipes_keep_protocol_in_logs_and_publish_exact_answer(provider, tmp_path):
    agent, _ = provider
    agent.environment["AGY_TEST_SCENARIO"] = "flood"
    agent.quota_reached_on_contains = ["quota reached"]
    agent.quota_reached_retry_delay_seconds = 0
    agent.quota_retry_max_attempts = 1
    prompt = '/plan λ "test"\n{"nested":true}\r\n'
    context = InvocationContext(
        "node", "task", "local", "executor", requested_reasoning="HIGH"
    )
    asyncio.run(invoke(provider, tmp_path, prompt, context=context))
    (call,) = calls(tmp_path)
    assert call["argv"] == [
        "--model",
        "workflow-slug",
        "--effort",
        "HIGH",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--disable-slash-commands",
    ]
    assert call["cwd"] == str(tmp_path)
    assert call["agent_env"] == "synthetic"
    assert call["stdin"].count("\n") == 1
    assert json.loads(call["stdin"]) == {
        "event": "user",
        "message": {"content": prompt},
    }
    assert (tmp_path / "answer").read_bytes() == b"Completed review.\r\n"
    log = (tmp_path / "answer.log").read_text()
    assert "quota reached in tool output" in log
    assert "permission denied warning" in log and "stderr complete" in log


@pytest.mark.parametrize(
    ("scenario", "message"),
    [
        ("early", "agy login"),
        ("nonzero", "Exit code 3"),
        ("failed", "Invalid model or effort"),
        ("zero-failed", "Invalid model or effort"),
        ("zero-auth", "Authentication required"),
        ("partial", "interrupted"),
        ("bad-json", "malformed"),
    ],
)
def test_unsuccessful_turn_never_publishes(provider, tmp_path, scenario, message):
    provider[0].environment["AGY_TEST_SCENARIO"] = scenario
    with pytest.raises(InvocationFailureError, match=message) as failure:
        asyncio.run(
            invoke(
                provider, tmp_path, "x" * 1_000_000 if scenario == "early" else "work"
            )
        )
    if scenario in ("zero-failed", "zero-auth", "partial"):
        assert failure.value.kind == "provider_error"
        assert failure.value.source == "stdout_json"
        assert failure.value.log_file == tmp_path / "answer.log"
    assert not (tmp_path / "answer").exists()


@pytest.mark.parametrize("scenario", ["missing-quota", "blank-quota"])
def test_incomplete_turn_retries_on_configured_stderr_quota(
    provider, tmp_path, scenario
):
    agent, _ = provider
    agent.environment["AGY_TEST_SCENARIO"] = scenario
    agent.quota_reached_on_contains = ["quota reached"]
    agent.quota_retry_max_attempts = 1
    agent.quota_reached_retry_delay_seconds = 0
    agent.quota_reset_sleep_floor_seconds = 0

    asyncio.run(invoke(provider, tmp_path))

    assert len(calls(tmp_path)) == 2
    assert (tmp_path / "answer").read_bytes() == b"Completed review.\r\n"


@pytest.mark.parametrize("scenario", ["retry", "quota", "zero-retry", "zero-quota"])
def test_retries_use_fresh_process_and_aggregate_once_per_result(
    provider, tmp_path, scenario
):
    agent, _ = provider
    agent.environment["AGY_TEST_SCENARIO"] = scenario
    agent.retry_on_exit_codes = [7] if scenario == "retry" else []
    agent.retry_on_output_contains = ["transient"] if scenario == "zero-retry" else []
    agent.max_retries = 1
    agent.retry_delay_seconds = 0
    agent.quota_reached_on_contains = ["QUOTA REACHED"]
    agent.quota_retry_max_attempts = 1
    agent.quota_reached_retry_delay_seconds = 0
    agent.quota_reset_sleep_floor_seconds = 0
    usages = []
    context = InvocationContext(
        "node",
        "task",
        "local",
        "executor",
        requested_reasoning="high",
        usage_recorder=usages.append,
    )
    asyncio.run(invoke(provider, tmp_path, context=context))
    first, second = calls(tmp_path)
    assert first.pop("pid") != second.pop("pid")
    assert first == second
    assert second["argv"][:4] == ["--model", "workflow-slug", "--effort", "high"]
    (usage,) = usages
    assert usage.attempt_count == usage.provider_usage_report_count == 2
    assert usage.output_extraction_status == "success"
    assert usage.provider_tokens["total"] == 28
    assert (tmp_path / "answer").read_bytes() == b"Completed review.\r\n"


@pytest.mark.parametrize(
    "answer",
    [
        "Completed review.",
        '{"event":"result","result":{"status":"ERROR","error":"example"}}',
    ],
    ids=["plain", "terminal-example"],
)
def test_stderr_retry_exhaustion_preserves_warning_after_success(
    provider, tmp_path, answer
):
    agent, _ = provider
    agent.environment["AGY_TEST_REVIEW"] = answer
    agent.retry_on_stderr_contains = ["permission denied warning"]
    agent.max_retries = 1
    agent.retry_delay_seconds = 0

    with pytest.raises(
        InvocationFailureError, match="matched retry conditions"
    ) as failure:
        asyncio.run(invoke(provider, tmp_path, "You are acting only as a reviewer."))

    assert len(calls(tmp_path)) == 2
    assert "permission denied warning" in str(failure.value)
    assert failure.value.summary.message == "permission denied warning"
    assert failure.value.source == "stderr_text"
    assert not (tmp_path / "answer").exists()


@pytest.mark.parametrize(
    ("quota", "message"),
    [
        (False, "matched retry conditions after 1 retries"),
        (True, "attempt ceiling of 1"),
    ],
    ids=["ordinary", "quota"],
)
def test_retry_exhaustion_preserves_provider_error(provider, tmp_path, quota, message):
    agent, _ = provider
    agent.environment["AGY_TEST_SCENARIO"] = "zero-failed"
    agent.retry_on_output_contains = ["Invalid model or effort"]
    agent.max_retries = 1
    agent.retry_delay_seconds = 0
    if quota:
        agent.quota_reached_on_contains = ["Invalid model or effort"]
        agent.quota_retry_max_attempts = 1
        agent.quota_reached_retry_delay_seconds = 0
        agent.quota_reset_sleep_floor_seconds = 0
    usages = []
    context = InvocationContext(
        "node", "task", "local", "executor", usage_recorder=usages.append
    )

    with pytest.raises(InvocationFailureError, match=message) as failure:
        asyncio.run(invoke(provider, tmp_path, context=context))

    assert failure.value.log_file == tmp_path / "answer.log"
    (usage,) = usages
    assert usage.attempt_count == usage.provider_usage_report_count == 2
    assert not (tmp_path / "answer").exists()
    assert usage.output_extraction_status == "provider_error"


def assert_reaped(root, prompt):
    with pytest.raises(ProcessLookupError):
        os.kill(int((root / f"ready-{prompt}").read_text()), 0)


@pytest.mark.parametrize(
    "timeout", ["invocation_timeout_seconds", "invocation_idle_timeout_seconds"]
)
def test_timeout_reaps_process(provider, tmp_path, timeout):
    agent, _ = provider
    agent.environment["AGY_TEST_SCENARIO"] = "hold"
    setattr(agent, timeout, 1)
    with pytest.raises(RuntimeError, match="(?i)timed out|timeout|produced no output"):
        asyncio.run(invoke(provider, tmp_path))
    assert_reaped(tmp_path, "work")
    assert not (tmp_path / "answer").exists()


@pytest.mark.race
def test_cancel_one_overlapping_turn_independently(provider, tmp_path):
    provider[0].environment["AGY_TEST_SCENARIO"] = "hold"

    async def scenario():
        async with (
            asyncio.timeout(load_policy().timeouts.scenario_seconds),
            asyncio.TaskGroup() as tasks,
        ):
            left = tasks.create_task(invoke(provider, tmp_path, "left", "left"))
            right = tasks.create_task(invoke(provider, tmp_path, "right", "right"))
            for name in ("left", "right"):
                await wait_for_receipt(tmp_path, f"ready-{name}")
            left.cancel()
            with pytest.raises(asyncio.CancelledError):
                await left
            assert_reaped(tmp_path, "left")
            assert not right.done()
            (tmp_path / "release-right").touch()

    asyncio.run(scenario())
    assert_reaped(tmp_path, "right")
    assert not (tmp_path / "left").exists()
    assert (tmp_path / "right").read_bytes() == b"Answer right\r\n"

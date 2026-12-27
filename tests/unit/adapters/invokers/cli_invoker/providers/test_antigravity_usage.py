import json

import pytest

from crewplane.adapters.invokers.cli_invoker.providers.antigravity_events import (
    decode_antigravity_usage,
    extract_antigravity_output,
)
from crewplane.architecture.contracts import (
    CommandResult,
    ProviderTokenUsage,
    UsageDecodeResult,
)


def result_with(**fields) -> CommandResult:
    step = '{"event":"step_update","step_update":{"usage":{"input_tokens":300}}}\n'
    result = {"status": "SUCCESS", "response": "answer", **fields}
    return CommandResult(
        0, step + json.dumps({"event": "result", "result": result}), ""
    )


def test_uses_only_cumulative_counters_including_failed_attempts():
    result = result_with(
        status="ERROR",
        usage={
            "input_tokens": 1000,
            "cache_read_tokens": 400,
            "output_tokens": 200,
            "thinking_tokens": 80,
            "total_tokens": 1200,
        },
    )
    assert decode_antigravity_usage(result) == UsageDecodeResult(
        tokens=ProviderTokenUsage(
            input=1400, cached_input=400, output=200, reasoning=80, total=1200
        ),
        valid_report_count=1,
    )


def test_zero_is_reported_and_missing_counts_stay_unknown():
    assert decode_antigravity_usage(
        result_with(usage={"input_tokens": 0})
    ) == UsageDecodeResult(
        tokens=ProviderTokenUsage(input=0),
        valid_report_count=1,
    )
    missing_input = result_with(usage={"cache_read_tokens": 3})
    assert decode_antigravity_usage(missing_input).tokens == ProviderTokenUsage(
        cached_input=3
    )
    cached_only = result_with(usage={"input_tokens": 0, "cache_read_tokens": 3})
    assert decode_antigravity_usage(cached_only).tokens == ProviderTokenUsage(
        input=3, cached_input=3
    )
    assert decode_antigravity_usage(result_with()) == UsageDecodeResult()
    assert decode_antigravity_usage(result_with(usage={})) == UsageDecodeResult()


@pytest.mark.parametrize(
    "usage",
    [
        None,
        [],
        True,
        {"input_tokens": -1},
        {"cache_read_tokens": False},
        {"output_tokens": "1"},
        {"thinking_tokens": {}},
        {"total_tokens": 1.1},
        {"input_tokens": 2, "output_tokens": None},
    ],
)
def test_malformed_usage_does_not_invalidate_answer(usage):
    result = result_with(usage=usage)
    decoded = decode_antigravity_usage(result)
    assert decoded.error and decoded.tokens is None and decoded.valid_report_count == 0
    assert extract_antigravity_output(result, None).output_text == "answer"

import json
from datetime import UTC, datetime

import pytest

from crewplane.adapters.invokers.cli_invoker.providers.antigravity import ANTIGRAVITY
from crewplane.adapters.invokers.cli_invoker.providers.antigravity_events import (
    extract_antigravity_output,
)
from crewplane.architecture.contracts import CommandResult, OutputExtractionResult


def terminal(**fields) -> str:
    return json.dumps({"event": "result", "result": {"status": "SUCCESS", **fields}})


@pytest.mark.parametrize("file_backed", [False, True])
def test_only_final_response_is_published_verbatim(tmp_path, file_backed):
    response = "  Answer λ\r\nsecond line\n "
    stream = "\n".join(
        [
            '{"event":"init","init":{}}',
            "",
            '{"event":"step_update","step_update":{"text_delta":"partial","step_type":"tool"}}',
            terminal(response=response),
        ]
    )
    result = CommandResult(0, stream, "permission denied")
    if file_backed:
        capture = tmp_path / "capture"
        capture.write_bytes(stream.encode())
        result = CommandResult(0, "ignored", "warning", stdout_path=capture)
    assert extract_antigravity_output(result, None) == OutputExtractionResult(
        response, "success"
    )


@pytest.mark.parametrize(
    ("stream", "status"),
    [
        ("", "missing"),
        ('{"event":"step_update"}', "missing"),
        (terminal(response=" \n"), "missing"),
        ("not json", "malformed"),
        (
            '{"event":"step_update","duration":NaN}\n' + terminal(response="bad"),
            "malformed",
        ),
        ("[]", "malformed"),
        ("{}", "malformed"),
        ('{"event":"result","result":false}', "malformed"),
        ('{"event":"result","result":{"response":"bad"}}', "malformed"),
        (terminal(response=5), "malformed"),
        (terminal(response="a") + "\n" + terminal(response="b"), "malformed"),
        (terminal(response="a") + "\nexception", "malformed"),
        (terminal(response="a") + '\n{"event":"init"}', "malformed"),
        (terminal(status="ERROR", response="partial"), "provider_error"),
        (terminal(response="partial", error="failed"), "provider_error"),
        *[
            (terminal(response="partial", finished_reason=reason), "provider_error")
            for reason in ("print_timeout", "interrupted", "error", None)
        ],
    ],
)
def test_never_falls_back_to_protocol_or_partial_text(stream, status):
    assert extract_antigravity_output(
        CommandResult(0, stream, "diagnostic"), None
    ) == OutputExtractionResult("", status)


def test_nonzero_exit_cannot_publish_even_a_success_event():
    result = CommandResult(7, terminal(response="partial"), "login required")
    assert (
        extract_antigravity_output(result, None).output_extraction_status != "success"
    )
    assert ANTIGRAVITY.failure_classifier(result).message == "login required"


def test_status_only_failure_prefers_native_stderr_and_matches_no_synthetic_text():
    stream = terminal(status="ERROR", response="private")
    result = CommandResult(1, stream, "Sign in with agy login")
    failure = ANTIGRAVITY.failure_classifier(result)
    assert failure.message == "Sign in with agy login"
    assert failure.source == "stderr_text"
    assert not ANTIGRAVITY.quota_classifier(
        result, ("turn ended", "private"), datetime.now(UTC)
    ).is_quota


@pytest.mark.parametrize("warning_count", [1, 100])
def test_stderr_summary_keeps_authentication_after_warnings(warning_count):
    stream = terminal(status="ERROR", finished_reason="error")
    diagnostic = "Authentication required. Run agy login."
    stderr = "permission denied warning\n" * warning_count + diagnostic
    failure = ANTIGRAVITY.failure_classifier(CommandResult(0, stream, stderr))
    assert failure.source == "stderr_text"
    assert failure.message.endswith(diagnostic)
    assert len(failure.message) <= 2000
    assert failure.condensed == (len(stderr) > 2000)
    if not failure.condensed:
        assert failure.message == stderr


def test_generic_error_reason_defers_to_authentication_diagnostic():
    stream = terminal(status="ERROR", finished_reason="error")
    result = CommandResult(0, stream, "Authentication required. Run agy login.")
    failure = ANTIGRAVITY.failure_classifier(result)
    assert failure.message == "Authentication required. Run agy login."
    assert failure.source == "stderr_text"


@pytest.mark.parametrize(
    ("reason", "stderr"),
    [
        ("error", ""),
        ("interrupted", ""),
        ("interrupted", "warning"),
        ("print_timeout", "warning"),
    ],
)
def test_termination_reason_precedence(reason, stderr):
    result = CommandResult(0, terminal(finished_reason=reason), stderr)
    failure = ANTIGRAVITY.failure_classifier(result)
    assert failure.message == reason
    assert failure.source == "stdout_json"


def test_extracted_terminal_example_without_stderr_has_neutral_retry_summary():
    answer = terminal(status="ERROR", error="quota reached")
    result = CommandResult(0, answer, "", stdout_is_extracted=True)

    summary = ANTIGRAVITY.failure_classifier(result)
    assert summary.source == "none"
    assert summary.message == "Antigravity completed the turn without diagnostics"
    assert not ANTIGRAVITY.quota_classifier(
        result, ("quota reached",), datetime.now(UTC)
    ).is_quota


def test_quota_hints_ignore_success_warnings_and_all_tool_and_answer_text():
    tool = '{"event":"step_update","step_update":{"text_delta":"quota reached"}}\n'
    answer = terminal(response="quota reached")
    for result in [
        CommandResult(0, tool + answer, "quota reached"),
        CommandResult(0, "answer", "quota reached", stdout_is_extracted=True),
        CommandResult(0, tool, "unrelated warning"),
        CommandResult(1, tool + answer, "unknown model"),
    ]:
        assert not ANTIGRAVITY.quota_classifier(
            result, ("quota reached",), datetime.now(UTC)
        ).is_quota


@pytest.mark.parametrize("returncode", [0, 1])
def test_only_configured_failure_diagnostics_match_quota(returncode):
    error = "QUOTA reached " + "x" * 3000
    stream = terminal(status="ERROR", error=error, response="private")
    result = CommandResult(returncode, stream, "")
    now = datetime.now(UTC)
    assert not ANTIGRAVITY.quota_classifier(result, (), now).is_quota
    classification = ANTIGRAVITY.quota_classifier(result, ("quota reached",), now)
    assert classification.is_quota and classification.reset_after_seconds is None
    message = ANTIGRAVITY.failure_classifier(result).message
    assert message.startswith("QUOTA reached") and len(message) <= 2000
    assert "private" not in message


@pytest.mark.parametrize(
    ("stream", "status"),
    [
        ("", "missing"),
        (terminal(response=" "), "missing"),
        (terminal(), "malformed"),
        (terminal(response=5), "malformed"),
    ],
)
def test_incomplete_turn_matches_only_configured_stderr_quota_hints(stream, status):
    result = CommandResult(0, stream, "quota reached")
    now = datetime.now(UTC)
    assert extract_antigravity_output(result, None) == OutputExtractionResult(
        "", status
    )
    assert not ANTIGRAVITY.quota_classifier(result, ("other",), now).is_quota
    assert ANTIGRAVITY.quota_classifier(result, ("quota reached",), now).is_quota


def test_stderr_quota_match_on_failed_process(tmp_path):
    path = tmp_path / "errors"
    path.write_bytes(b"QUOTA EXCEEDED\n")
    result = CommandResult(1, "", "", stderr_path=path)
    assert ANTIGRAVITY.quota_classifier(
        result, ("quota exceeded",), datetime.now(UTC)
    ).is_quota
    assert ANTIGRAVITY.failure_classifier(result).message == "QUOTA EXCEEDED"

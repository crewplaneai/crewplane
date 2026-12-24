"""Check recognition uses only completed, bounded Codex command observations."""

import json

import pytest

from crewplane.adapters.invokers.cli_invoker.providers.codex_checks import (
    EVENT_LIMIT,
    STREAM_LIMIT,
    capture_checks,
)
from crewplane.architecture.contracts import CommandResult
from crewplane.architecture.contracts.checks import (
    MAX_CHECK_BYTES,
    MAX_CHECKS,
    MAX_TARGETS,
)


def event(command="pytest", output="1 passed in 0.12s", code=0, status="completed"):
    return (
        json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "type": "command_execution",
                    "command": command,
                    "aggregated_output": output,
                    "exit_code": code,
                    "status": status,
                    "diagnostic": "secret-diagnostic",
                },
            }
        )
        + "\n"
    )


@pytest.mark.parametrize(
    "runner",
    [
        "pytest",
        "python3.13 -m pytest",
        ".venv/bin/python -m pytest",
        "python scripts/run_tests.py",
    ],
)
def test_check_targets_are_selectors_without_parameters_or_diagnostics(runner):
    command = f"{runner} -q --basetemp sensitive tests/test_auth.py::TestFlow::test_fix tests/test_auth.py::test_fix tests/test_fallback.py"
    record = event(
        command, "secret message\n=== 3 passed, 1 skipped, 2 warnings in 0.7s ==="
    )
    capture = capture_checks(CommandResult(0, record, "secret stderr"))
    (item,) = capture.observations
    assert item.targets == ("test_fix", "test_fallback")
    assert (item.result, item.passed, item.skipped) == ("passed", 3, 1)
    assert not capture.incomplete
    for token in ["secret", "sensitive", "-q", "tests/", "TestFlow", runner]:
        assert token not in capture.model_dump_json()


@pytest.mark.parametrize(
    ("selector", "summary"),
    [
        ("-k smoke", "1 passed, 1 deselected"),
        ("-k smoke", "1 passed"),
        ("-k test_audit", "1 passed"),
        ("-ktest_audit", "1 passed"),
        ("-m private_marker", "1 passed"),
        ("", "1 passed, 1 deselected"),
    ],
)
def test_filtered_pass_cannot_verify_a_specific_target(selector, summary):
    command = f"pytest test_policy.py::test_audit test_policy.py::test_smoke {selector}"
    capture = capture_checks(CommandResult(0, event(command, f"{summary} in 0.1s"), ""))
    (item,) = capture.observations
    assert item.incomplete and not item.targets
    assert item.passed == 1
    assert "private_marker" not in capture.model_dump_json()


@pytest.mark.parametrize(
    "selector",
    [
        "tests/test_policy.py::test_audit -k private_marker",
        "tests/test_policy.py::test_audit -kTEST_AUDIT",
        "tests/test_policy.py::test_audit[private_marker]",
        "../private_marker/test_policy.py::test_audit",
        "/private_marker/test_policy.py::test_audit",
        "tests/test_policy.py::TestPrivate",
    ],
)
@pytest.mark.parametrize("failed", [True, False])
def test_uncertain_negative_retains_only_the_outcome(selector, failed):
    command = f"pytest {selector}"
    record = (
        event(command, "1 failed in 0.1s", 1, "failed")
        if failed
        else event(command, "1 skipped in 0.1s")
    )
    capture = capture_checks(CommandResult(0, record, ""))
    (check,) = capture.observations
    assert check.incomplete and not check.targets and check.target_sha256 is None
    assert check.result == ("failed" if failed else "skipped")
    assert "private" not in capture.model_dump_json().lower()


@pytest.mark.parametrize("parameter", ["", "[linux]"])
def test_single_parameter_case_cannot_certify_the_whole_check(parameter):
    name = "test_interactive_export_memory_budget"
    record = event(f"pytest 'tests/test_exports.py::{name}{parameter}'")
    capture = capture_checks(CommandResult(0, record, ""))
    (item,) = capture.observations
    assert item.passed == 1
    assert item.incomplete is bool(parameter)
    assert item.targets == (() if parameter else (name,))
    assert "linux" not in capture.model_dump_json()


@pytest.mark.parametrize(
    "selectors",
    [
        "tests/test_policy.py::test_audit tests/test_other.py::test_fix[private]",
        "tests/test_policy.py::test_audit tests/smoke",
        "/private/test_other.py tests/test_policy.py::test_audit",
        "tests/test_policy.py::test_audit tests/test_other.py::TestGroup",
    ],
)
@pytest.mark.parametrize("skipped", [False, True])
def test_partial_selection_omits_ambiguous_targets(selectors, skipped):
    summary = "1 passed, 1 skipped" if skipped else "1 passed"
    record = event(f"pytest {selectors}", f"{summary} in 0.12s")
    capture = capture_checks(CommandResult(0, record, ""))
    (item,) = capture.observations
    assert item.incomplete
    assert not item.targets and item.target_sha256 is None
    assert (item.passed, item.skipped) == (1, int(skipped))
    for token in ("tests/", "smoke", "private", "test_other", "TestGroup"):
        assert token not in capture.model_dump_json()


def test_focused_selector_preserves_module_and_class_identity_privately():
    import hashlib

    target = "tests/test_backups.py::TestDaily::test_restore"
    command = f"pytest ./{target}"
    other = "tests/test_other.py::TestDaily::test_restore"
    stream = event(command) + event(f"{command} {other}")
    focused, ambiguous = capture_checks(CommandResult(0, stream, "")).observations
    assert focused.target_sha256 == hashlib.sha256(target.encode()).hexdigest()
    assert ambiguous.target_sha256 is None
    with pytest.raises(ValueError, match="exactly one"):
        type(focused).model_validate(
            {**focused.model_dump(), "targets": ("test_restore", "test_other")}
        )
    assert "TestDaily" not in focused.model_dump_json()
    assert "tests/" not in focused.model_dump_json()
    assert ambiguous.incomplete


def test_single_passing_module_cannot_certify_a_named_test():
    # The module contains only test_smoke. Its filename is not a test result.
    module = "pytest tests/test_policy.py"
    stream = event(module) + event(module + "::test_smoke")
    aggregate, focused = capture_checks(CommandResult(0, stream, "")).observations
    assert aggregate.passed == 1 and aggregate.incomplete
    assert focused.targets == ("test_smoke",)
    assert focused.passed == 1 and not focused.incomplete


def test_failed_regression_and_exit_preserving_recheck(tmp_path):
    wrapper = "/usr/bin/zsh -lc 'uv run --locked --extra dev python scripts/run_tests.py --profile local --coverage off tests/unit/test_memory.py::test_title {} > /tmp/private.log 2>&1; result=$?; tail -38 /tmp/private.log; exit $result'"
    path = tmp_path / "stdout"
    path.write_bytes(
        (
            event(
                wrapper.format("tests/test_other.py"),
                "16 failed, 40 passed in 7.24s",
                1,
                "failed",
            )
            + event(
                wrapper.format("tests/test_steps.py::test_body"), "48 passed in 6.95s"
            )
        ).encode()
    )
    capture = capture_checks(CommandResult(0, "", "", stdout_path=path))
    first, last = capture.observations
    assert (first.result, first.failed, first.passed, first.ordinal) == (
        "failed",
        16,
        40,
        1,
    )
    assert (last.result, last.passed, last.ordinal) == ("passed", 48, 2)
    assert first.targets == ("test_title", "test_other")
    assert last.targets == ("test_title", "test_body")
    assert "private" not in capture.model_dump_json()
    assert path.exists()


@pytest.mark.parametrize(
    "runner",
    [
        "python -m pytest",
        "pytest",
        "python scripts/run_tests.py --coverage off",
        "./.venv/bin/pytest",
        "./.venv/bin/python -m pytest",
        "/project/.venv/bin/python -m pytest",
        "./.venv/bin/python ./scripts/run_tests.py",
    ],
)
def test_locked_recheck_keeps_failure_after_pass(runner):
    selector = "tests/test_api.py::test_audit"
    recheck = f"/bin/bash -lc 'uv run --locked {runner} {selector}'"
    stream = event(f"pytest {selector}") + event(
        recheck, "1 failed in 0.1s", 1, "failed"
    )

    capture = capture_checks(CommandResult(0, stream, ""))

    assert not capture.incomplete
    assert [(obs.targets, obs.result) for obs in capture.observations] == [
        (("test_audit",), "passed"),
        (("test_audit",), "failed"),
    ]


@pytest.mark.parametrize(
    "line",
    [
        event("echo pytest"),
        event("pytest && echo done"),
        event("pytest | tail -1"),
        event("pytest; exit 0"),
        event("pytest $PRIVATE"),
        event("pytest --private tests/test_sensitive.py"),
        event("pytest # tests/test_sensitive.py"),
        event("pytest --collect-only tests/test_fix.py"),
        event("pytest 'unclosed"),
        event().replace("item.completed", "item.started"),
        event().replace("command_execution", "agent_message"),
        event(code=None),
        event(code=True),
        event(status="declined"),
        event(code=2, status="failed"),
        event(status="failed"),
        event(code=1, status="failed"),
        event(output="no tests ran in 1s"),
        event(output="0 passed in 0.01s"),
        event(output="2 passed, 1 failed in 1s"),
        event(output="2 passed, 3 passed in 1s"),
        event(output="2 passed in 1s\ninterrupted"),
        event(output="..."),
        event(output="1 error in 1s"),
        event(output="unknown in 1s"),
        event(output="1 xfailed in 1s"),
        event(
            "pytest test_policy.py::test_audit test_policy.py::test_smoke",
            "1 passed, 1 xfailed in 0.12s",
        ),
        event(
            "pytest test_policy.py::test_audit test_policy.py::test_smoke",
            "1 passed, 1 xpassed in 0.12s",
        ),
        event().replace('"pytest"', "null"),
        "[]\n",
        "{malformed\n",
        event("uv run"),
        event("python -m other"),
    ],
)
def test_ambiguous_or_malformed_data_cannot_establish_a_pass(line):
    capture = capture_checks(CommandResult(0, line, event()))
    assert capture is None or (capture.incomplete and not capture.observations)


@pytest.mark.parametrize("include_start", [False, True])
@pytest.mark.parametrize(
    "recheck_command",
    [
        "pytest tests/test_policy.py::test_audit --tb=short",
        "uv run --locked pytest tests/test_policy.py::test_audit --tb=short",
        'pytest tests/test_policy.py::test_audit --junitxml "$TMPDIR/audit.xml"',
        "pytest tests/test_policy.py::test_audit | tail -1",
        "/bin/bash -lc 'cd tests && pytest test_policy.py::test_audit'",
        "/bin/bash -c 'cd tests && ../.venv/bin/pytest -q test_policy.py::test_audit'",
        "/opt/venv/bin/pytest tests/test_policy.py::test_audit",
        "/bin/bash -lc 'cd tests; pytest test_policy.py::test_audit'",
        "/bin/bash -lc 'git diff --check && pytest tests/test_policy.py::test_audit'",
        "make lint; uv run --locked python -m pytest tests/test_policy.py::test_audit",
        "PYTHONPATH=src pytest tests/test_policy.py::test_audit",
        "/bin/bash -lc 'env PYTHONPATH=src pytest tests/test_policy.py::test_audit'",
        "cd tests && uv run --locked python -m pytest test_policy.py::test_audit",
        pytest.param("pytest " + "tests/test_private.py " * 800, id="oversized"),
        '/usr/bin/zsh -lc "pytest tests/test_policy.py --tb=short"',
        "/usr/bin/zsh -lc \"pytest tests/test_policy.py -k 'audit or smoke'\"",
        (
            '/usr/bin/zsh -lc "uv run --locked --extra dev python scripts/run_tests.py '
            "tests/test_policy.py -k 'audit or smoke' > /tmp/private.log 2>&1; "
            """result="'$?; tail -4 /tmp/private.log; exit $result'"""
        ),
    ],
)
def test_unsupported_recheck_marks_earlier_pass_incomplete(
    include_start, recheck_command
):
    command = "pytest tests/test_policy.py::test_audit"
    recheck = json.loads(event(recheck_command, "1 failed in 0.1s", 1, "failed"))
    recheck["item"]["id"] = "recheck"
    stream = event(command)
    if include_start:
        stream += json.dumps({**recheck, "type": "item.started"}) + "\n"
    stream += json.dumps(recheck) + "\n"

    capture = capture_checks(CommandResult(0, stream, ""))

    assert capture.incomplete
    (passed,) = capture.observations
    assert passed.targets == ("test_audit",) and passed.passed == 1
    for private in ("--tb", "TMPDIR", "audit.xml", "tail", "test_private", "smoke"):
        assert private not in capture.model_dump_json()


@pytest.mark.parametrize(
    "command",
    [
        "echo pytest --tb=short",
        "cd tests && echo pytest",
        "cd tests && echo ../.venv/bin/pytest",
        "cd tests; echo pytest",
        "git diff --check && echo pytest",
        'echo "git diff --check && pytest tests/test_policy.py"',
        "PYTHONPATH=src echo pytest",
        "env PYTHONPATH=src echo pytest",
        'echo pytest "$TMPDIR"',
        "/usr/bin/zsh -lc \"echo pytest -k 'audit or smoke'\"",
        pytest.param("echo pytest " + "x" * 17000, id="oversized"),
    ],
)
def test_unrelated_command_does_not_qualify_an_independent_pass(command):
    stream = event() + event(command)
    capture = capture_checks(CommandResult(0, stream, ""))
    assert not capture.incomplete and len(capture.observations) == 1


def test_unfinished_check_is_marked_without_invalidating_an_independent_recheck():
    record = json.loads(event())
    record["item"]["id"] = "test-command"
    completed = json.dumps(record) + "\n"
    record["type"] = "item.started"
    started = json.dumps(record) + "\n"
    interrupted = capture_checks(CommandResult(0, started + event(), ""))
    assert interrupted.incomplete and len(interrupted.observations) == 1
    finished = capture_checks(CommandResult(0, started + completed, ""))
    assert not finished.incomplete and len(finished.observations) == 1


def test_command_update_ignores_unsupported_options():
    update = event("pytest --unknown").replace("item.completed", "item.updated")

    assert capture_checks(CommandResult(0, update, "")) is None


def test_unrelated_completion_with_matching_id_leaves_check_pending():
    started = json.loads(event())
    started["type"] = "item.started"
    started["item"]["id"] = "check"
    unrelated = json.loads(event("echo pytest"))
    unrelated["item"]["id"] = "check"
    stream = json.dumps(started) + "\n" + json.dumps(unrelated)

    capture = capture_checks(CommandResult(0, stream, ""))

    assert capture.incomplete and not capture.observations


def test_inconsistent_summary_preserves_checks_before_and_after_it():
    stream = event() + event(output="1 failed in 1s") + event()

    capture = capture_checks(CommandResult(0, stream, ""))

    assert capture.incomplete
    assert [item.ordinal for item in capture.observations] == [1, 3]


def test_missing_and_oversized_capture_limits(tmp_path):
    path = tmp_path / "stream"
    assert capture_checks(CommandResult(0, event(), "", path)).incomplete
    assert capture_checks(CommandResult(1, event(), "")) is None
    assert capture_checks(CommandResult(0, "x" * (STREAM_LIMIT + 1), "")).incomplete
    path.write_bytes((event() + "x" * STREAM_LIMIT).encode())
    capture = capture_checks(CommandResult(0, "", "", path))
    assert capture.incomplete and not capture.observations
    path.write_bytes(
        (
            event(output="x" * EVENT_LIMIT + "\n1 passed in 1s")
            + event(output="2 skipped in 1s")
        ).encode()
    )
    capture = capture_checks(CommandResult(0, "", "", path))
    assert capture.incomplete
    (item,) = capture.observations
    assert item.result == "skipped" and item.skipped == 2


def test_retention_preserves_failure_and_latest_recheck_and_marks_overflow():
    command = "pytest " + " ".join(f"tests/test_case{i}.py" for i in range(30))
    stream = (
        event(output="1 error in 1s", code=1, status="failed") + event(command) * 20
    )
    capture = capture_checks(CommandResult(0, stream, ""))
    assert capture.incomplete and len(capture.observations) == MAX_CHECKS
    assert capture.observations[0].errors == 1
    last = capture.observations[-1]
    assert last.ordinal == 21 and last.incomplete and len(last.targets) == MAX_TARGETS
    assert len(capture.model_dump_json().encode()) <= MAX_CHECK_BYTES


def test_retention_evicts_a_pass_before_protecting_the_next_failure():
    failure = event(output="1 failed in 1s", code=1, status="failed")
    stream = event() + failure + event() * MAX_CHECKS

    capture = capture_checks(CommandResult(0, stream, ""))

    assert capture.incomplete
    assert [item.ordinal for item in capture.observations] == [
        2,
        *range(4, MAX_CHECKS + 3),
    ]


def test_oversized_event_counts_once_and_consumes_the_stream_budget(tmp_path):
    path = tmp_path / "stdout"
    check = event().encode()
    oversized = b"x" * (STREAM_LIMIT - 2 * len(check) - 1) + b"\n"
    path.write_bytes(check + oversized + check)
    result = CommandResult(0, "", "", stdout_path=path)

    capture = capture_checks(result)
    assert capture.incomplete
    assert [item.ordinal for item in capture.observations] == [1, 3]

    path.write_bytes(check + oversized + check + b"x")
    overflow = capture_checks(result)
    assert overflow.incomplete and not overflow.observations


@pytest.mark.parametrize("length", [96, 97])
def test_matching_completion_cannot_repair_an_oversized_start_id(length):
    record = json.loads(event())
    record["item"]["id"] = "x" * length
    started = json.dumps({**record, "type": "item.started"})
    stream = started + "\n" + json.dumps(record)

    capture = capture_checks(CommandResult(0, stream, ""))

    assert capture.incomplete is (length > 96)
    assert [item.ordinal for item in capture.observations] == [2]


@pytest.mark.parametrize(
    "summary", ["1 skipped", "1 passed, 1 skipped", "1 passed", "1 failed"]
)
def test_aggregate_only_exposes_bounded_names(summary):
    targets = tuple(f"test_{i}" for i in range(MAX_TARGETS))
    selectors = " ".join(
        f"tests/test_checks.py::{name}" for name in (*targets, "test_extra")
    )
    failed = "failed" in summary
    record = event(
        f"pytest {selectors}",
        f"{summary} in 0.1s",
        int(failed),
        "failed" if failed else "completed",
    )
    capture = capture_checks(CommandResult(0, record, ""))
    (check,) = capture.observations
    assert check.incomplete and check.targets == targets
    assert check.target_sha256 is None
    assert not capture.incomplete


@pytest.mark.parametrize("summary", ["1 skipped in 1s", "1 passed, 1 skipped in 1s"])
def test_skipped_eviction_marks_the_entire_capture_incomplete(summary):
    from crewplane.architecture.contracts.checks import CheckCapture

    skipped = event("pytest tests/test_backups.py::test_policy", summary)
    stream = skipped + event("pytest tests/test_jobs.py::test_sync") * (MAX_CHECKS + 1)
    capture = capture_checks(CommandResult(0, stream, "")).at_attempt(2)
    assert capture.incomplete and capture.observations[0].ordinal == 3
    assert CheckCapture.from_event(capture.model_dump(), 2) == capture


def test_target_limit_still_checks_duplicate_and_invalid_selectors():
    targets = tuple(f"test_{i}" for i in range(MAX_TARGETS))
    command = "pytest " + " ".join(f"{name}.py" for name in targets)
    stream = event(f"{command} test_0.py") + event(f"{command} tests/")

    capture = capture_checks(CommandResult(0, stream, ""))

    duplicate, invalid = capture.observations
    assert duplicate.incomplete and duplicate.targets == targets
    assert invalid.incomplete and not invalid.targets

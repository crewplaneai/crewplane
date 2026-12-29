from pathlib import Path

import pytest

from crewplane.adapters.invokers.cli_invoker import (
    CliInvocationRequest,
    command_strategy,
)
from crewplane.adapters.invokers.cli_invoker.capabilities import (
    build_cli_invocation_plan,
)
from crewplane.adapters.invokers.cli_invoker.providers.antigravity import ANTIGRAVITY
from crewplane.architecture.contracts import InvocationContext
from crewplane.core.config import AgentConfig

pytestmark = pytest.mark.usefixtures("posix_cli_plans")

STREAM_ARGS = [
    "--input-format",
    "stream-json",
    "--output-format",
    "stream-json",
    "--disable-slash-commands",
]


def request(
    model=None, reasoning=None, command=None, **options
) -> CliInvocationRequest:
    return CliInvocationRequest(
        AgentConfig(cli_cmd=command or ["agy"], provider_kind="antigravity", **options),
        model,
        requested_reasoning=reasoning,
        command_strategy=command_strategy.command_strategy(),
    )


def test_one_literal_user_event_and_native_defaults(monkeypatch):
    monkeypatch.setenv("PATH", "")
    prompt = '/run "中文 λ"\r\n{"x":"\\\\n"}\n--help'
    command = ANTIGRAVITY.build_command(request(), prompt)
    assert command.cmd == ["agy", *STREAM_ARGS]
    assert (
        command.stdin_data
        == (
            '{"event":"user","message":{"content":"/run \\"中文 λ\\"\\r\\n'
            '{\\"x\\":\\"\\\\\\\\n\\"}\\n--help"}}\n'
        ).encode()
    )
    assert command.structured_output_file is None


def test_explicit_executable_and_native_overrides(tmp_path: Path) -> None:
    executable = tmp_path / "my agy"
    executable.touch(mode=0o755)
    extra = ["--agent", "helper", "--mode=plan", "--sandbox"]
    invocation = request("model-a", "Very_High", [str(executable)], extra_args=extra)
    command = ANTIGRAVITY.build_command(invocation, "prompt")
    assert command.cmd == [
        executable.resolve(strict=True).as_posix(),
        "--model",
        "model-a",
        "--effort",
        "Very_High",
        *extra,
        *STREAM_ARGS,
    ]


@pytest.mark.parametrize("model", [None, "model-a"])
def test_custom_model_arg_cannot_change_managed_arguments(model):
    invocation = request(model, "high", model_arg="--agent")
    ANTIGRAVITY.validate_request(invocation)
    command = ANTIGRAVITY.build_command(invocation, "prompt")
    default = ANTIGRAVITY.build_command(request(model, "high"), "prompt")
    assert command.cmd == default.cmd


@pytest.mark.parametrize(
    "options",
    [
        {"command": ["agy", "--continue"]},
        {"command": ["--bad"]},
        {"command": ["agy\0"]},
        {"prompt_transport_arg": "-p"},
        {"prompt_transport": "argv", "prompt_transport_arg": "-p"},
        {"model": "  "},
        {"model": "-p"},
        {"model": "bad\0"},
        {"model": "model\nname"},
        {"reasoning": "--bad"},
    ],
)
def test_invalid_requests_fail_validation_and_planning(options, tmp_path):
    invocation = request(**options)
    with pytest.raises(ValueError, match="Antigravity"):
        ANTIGRAVITY.validate_request(invocation)
    with pytest.raises(ValueError, match="Antigravity"):
        build_cli_invocation_plan(
            invocation.config,
            invocation.model,
            "prompt",
            tmp_path / "answer.md",
            InvocationContext(
                "node",
                "task",
                "antigravity",
                "executor",
                requested_reasoning=invocation.requested_reasoning,
            ),
        )


@pytest.mark.parametrize(
    "extra",
    [
        ["--agent=worker", "--mode", "accept-edits"],
        ["--mode", "auto", "--sandbox=true"],
    ],
)
def test_supported_extra_args_are_preserved(extra, monkeypatch):
    monkeypatch.setenv("PATH", "")
    command = ANTIGRAVITY.build_command(request(extra_args=extra), "prompt")
    assert command.cmd == ["agy", *extra, *STREAM_ARGS]


@pytest.mark.parametrize(
    "extra",
    [
        ["--model", "m"],
        ["--effort=high"],
        ["--input-format", "text"],
        ["--output-format=json"],
        ["-p"],
        ["--prompt-interactive"],
        ["--continue"],
        ["--conversation=other"],
        ["--remote-agent"],
        ["--project"],
        ["--new-project"],
        ["--add-dir"],
        ["--json-schema"],
        ["--dangerously-skip-permissions"],
        ["--print-timeout"],
        ["--"],
        ["a prompt"],
        ["--agent"],
        ["--agent="],
        ["--agent", "--sandbox"],
        ["--agent", "a", "--agent=b"],
        ["--agent=a\0"],
        ["--mode", "bad"],
        ["--mode", "plan", "--mode=auto"],
        ["--sandbox=bad"],
        ["--sandbox", "--sandbox"],
        ["--sandbox", "false"],
    ],
)
def test_rejects_unmanaged_arguments_and_competing_selectors(extra):
    with pytest.raises(ValueError, match="Antigravity"):
        ANTIGRAVITY.validate_request(request(extra_args=extra))

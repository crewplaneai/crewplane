import base64
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from rich.console import Console

from crewplane.cli.run import terminal
from crewplane.cli.workflow_context import CliWorkflowPaths
from crewplane.core import platform
from crewplane.core.config import Config, IntegrationSpec
from crewplane.version import SCHEMA_VERSION
from tests.helpers.platforms import requires_posix, symlink_or_skip


class Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.mark.parametrize("no_color", [False, True])
def test_completion_replays_only_permitted_styles(
    no_color: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    if no_color:
        monkeypatch.setenv("NO_COLOR", "1")
    else:
        monkeypatch.delenv("NO_COLOR", raising=False)
    stream = Terminal()
    console = Console(file=stream, color_system="standard", width=10)
    session = terminal.TerminalRun("tmux", "test", console)
    message = "[red]literal[/red]"
    colored = f"\x1b[31m{message}\x1b[0m"
    result = io.BytesIO(json.dumps([1, f"\x1b[2J{colored}\n"]).encode() + b"\n")

    assert session.read_completion(result) == 1
    assert stream.getvalue() == (message if no_color else colored) + "\n"


@pytest.mark.parametrize(
    "windows,stdin,stdout",
    [(True, True, True), (False, False, True), (False, True, False)],
)
def test_unsupported_or_redirected_skips_discovery(
    windows: bool,
    stdin: bool,
    stdout: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_discovery(name: str) -> None:
        pytest.fail(f"unexpected executable lookup: {name}")

    console = Console(file=Terminal() if stdout else io.StringIO(), force_terminal=True)
    with monkeypatch.context() as patch:
        patch.setenv("TERM", "xterm-256color")
        patch.setattr(platform, "is_native_windows", lambda: windows)
        patch.setattr("sys.stdin", Terminal() if stdin else io.StringIO())
        patch.setattr("shutil.which", unexpected_discovery)
        assert (
            terminal.runner_executable(
                Config(version=SCHEMA_VERSION, agents={}), console
            )
            is None
        )


@requires_posix
@pytest.mark.parametrize("term", [None, "", "dumb", "UNKNOWN"])
def test_incompatible_terminal_runs_inline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, term: str | None
) -> None:
    (tmp_path / "tmux").touch(mode=0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(sys, "stdin", Terminal())
    if term is None:
        monkeypatch.delenv("TERM", raising=False)
    else:
        monkeypatch.setenv("TERM", term)
    stream = Terminal()
    config = Config(version=SCHEMA_VERSION, agents={})
    assert terminal.runner_executable(config, Console(file=stream)) is None
    assert "without disconnect protection" in stream.getvalue()


@requires_posix
@pytest.mark.parametrize(
    "implementation, expected",
    [
        ("tmux", "custom tmux"),
        ("crewplane.adapters.ui.tmux:TmuxUIAdapter", "custom tmux"),
        ("crewplane.adapters.ui.tmux.TmuxUIAdapter", "custom tmux"),
        ("none", "tmux"),
        ("unknown.module.Adapter", "tmux"),
    ],
)
def test_read_only_builtin_executable_without_loading_ui(
    implementation: str, expected: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = Config(version=SCHEMA_VERSION, agents={})
    config.settings.integrations.ui = IntegrationSpec(
        implementation=implementation, options={"tmux_executable": "custom tmux"}
    )
    for name in ["tmux", "custom tmux"]:
        (tmp_path / name).touch(mode=0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(sys, "stdin", Terminal())
    assert terminal.runner_executable(config, Console(file=Terminal())) == str(
        tmp_path / expected
    )


@requires_posix
def test_runner_preserves_parent_traversal_after_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = tmp_path / "release"
    (release / "share").mkdir(parents=True)
    executable = release / "tmux"
    executable.touch(mode=0o700)
    symlink_or_skip(tmp_path / "current", release / "share", target_is_directory=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(sys, "stdin", Terminal())
    config = Config(version=SCHEMA_VERSION, agents={})
    config.settings.integrations.ui = IntegrationSpec(
        implementation="tmux", options={"tmux_executable": "current/../tmux"}
    )

    runner = terminal.runner_executable(config, Console(file=Terminal()))

    assert runner is not None
    assert Path(runner).is_absolute()
    assert Path(runner).resolve(strict=True) == executable.resolve()


@requires_posix
def test_no_tmux_allows_inline_execution(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = Config(version=SCHEMA_VERSION, agents={})
    stream = Terminal()
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(sys, "stdin", Terminal())
    assert (
        terminal.runner_executable(config, Console(file=stream, color_system=None))
        is None
    )
    assert "without disconnect protection" in stream.getvalue()


@requires_posix
@pytest.mark.parametrize(
    "scenario, message",
    [
        ("rejected", "permission denied"),
        ("timeout", "may have started"),
        ("vanished", "No workflow result"),
        ("corrupt", "No workflow result"),
        ("detach", "still running"),
        ("attach-error", "still running"),
        ("probe-error", "Cannot confirm workflow"),
        ("early-exit", "completed before attach"),
        ("finish-during-probe", "completed while checking"),
    ],
)
def test_launch_and_attach_never_redispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str, message: str
) -> None:
    executable = str(tmp_path / "custom 'tmux'")
    paths = CliWorkflowPaths(
        tmp_path / "run #{} ;", tmp_path / "c' ;", tmp_path, tmp_path / ".crewplane"
    )
    viewer = io.StringIO()
    calls: list[list[str]] = []
    receipt: Path | None = None

    def tmux(
        command: list[str], env: dict[str, str], **kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        nonlocal receipt
        assert not {"TMUX", "TMUX_PANE"} & env.keys()
        assert not kwargs.get("shell")
        assert command[:2] == [executable, "-L"]
        calls.append(command)
        if "new-session" in command:
            assert command[3:-2] == [
                "-f",
                os.devnull,
                "new-session",
                "-d",
                "-s",
                "workflow",
                sys.executable,
                "-P",
                "-m",
                "crewplane.cli.run.terminal_worker",
            ]
            assert json.loads(base64.urlsafe_b64decode(command[-2])) == [
                str(paths.tasks),
                str(paths.config),
                True,
                True,
            ]
            receipt = Path(tempfile.gettempdir()) / command[-1]
            assert receipt.stat().st_mode & 0o077 == 0
            if scenario == "rejected":
                return subprocess.CompletedProcess(
                    command, 1, stderr=b"permission denied"
                )
            if scenario == "timeout":
                raise subprocess.TimeoutExpired(command, 10)
            if scenario == "early-exit":
                receipt.write_bytes(b'[0, "completed before attach"]\n')
        elif "attach-session" in command:
            assert command[3:] == ["-N", "attach-session", "-t", "workflow"]
            if scenario == "vanished":
                return subprocess.CompletedProcess(command, 1, stderr=b"no server")
            if scenario == "attach-error":
                raise OSError("no terminal")
            return subprocess.CompletedProcess(command, 0)
        else:
            assert command[3:] == ["has-session", "-t", "workflow"]
            assert receipt is not None
            if scenario == "finish-during-probe":
                receipt.write_bytes(b'[130, "completed while checking"]\n')
            if scenario == "probe-error":
                raise subprocess.TimeoutExpired(command, 10)
            if scenario == "corrupt":
                receipt.write_bytes(b"not json\n")
            return subprocess.CompletedProcess(
                command, 0 if scenario in ("detach", "attach-error") else 1
            )
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setenv("TMUX", "user,1,0")
    monkeypatch.setenv("TMUX_PANE", "%7")
    monkeypatch.setattr(subprocess, "run", tmux)
    code = terminal.run_in_terminal(
        executable, paths, True, True, Console(file=viewer, width=240)
    )
    assert code == {"early-exit": 0, "finish-during-probe": 130}.get(scenario, 1)
    assert message in viewer.getvalue()
    assert sum("new-session" in call for call in calls) == 1
    assert len({call[2] for call in calls}) == 1
    # Linux's 108-byte socket path must fit a 73-byte TMUX_TMPDIR and a final NUL.
    assert 73 + len(os.fsencode(f"/tmux-1000/{calls[0][2]}")) < 108
    assert receipt is not None and not receipt.exists()
    if scenario in ("detach", "attach-error"):
        reconnect = shlex.split(viewer.getvalue().split("Reconnect: ")[-1])
        assert reconnect[-len(calls[1]) :] == calls[1]
    if scenario in ("timeout", "rejected", "early-exit"):
        assert all("attach-session" not in call for call in calls)

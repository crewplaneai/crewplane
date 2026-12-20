"""Protect a foreground CLI invocation, independently of its live observer."""

from __future__ import annotations

import base64
import json
import os
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from rich.console import Console
from rich.text import Text

from crewplane.architecture.contracts import TmuxUiOptions
from crewplane.architecture.loader import is_builtin_implementation
from crewplane.cli.workflow_context import CliWorkflowPaths
from crewplane.core import platform
from crewplane.core.config import Config

SESSION = "workflow"
COMMAND_TIMEOUT = 10
TERMINAL_TAIL_CHARS = 32_768
RESULT_PREFIX = "crewplane-result-"
CALLER_TERMINAL_ENV = "_CREWPLANE_CALLER_TERMINAL"
TERMINAL_VARIABLES = (
    "TERM",
    "TERM_PROGRAM",
    "TERM_PROGRAM_VERSION",
    "TMUX",
    "TMUX_PANE",
    "TMUX_TMPDIR",
    "PWD",
    "SHELL",
)


def runner_executable(config: Config, console: Console) -> str | None:
    """Select a runner only for real interactive streams, before any probes."""
    if not platform.support_policy().tmux:
        return None
    if not sys.stdin or not sys.stdin.isatty() or not console.file.isatty():
        return None

    if os.environ.get("TERM", "").lower() in {"", "dumb", "unknown"}:
        console.print(
            "Warning: terminal type unavailable or incompatible with tmux; "
            "running inline without disconnect protection."
        )
        return None

    name = TmuxUiOptions.tmux_executable
    ui = config.settings.integrations.ui
    if is_builtin_implementation("ui", ui.implementation, "tmux"):
        configured = ui.options.get("tmux_executable")
        if isinstance(configured, str) and configured.strip():
            name = configured
    executable = shutil.which(name)
    if executable is None:
        console.print(
            f"Warning: {name} not found; running inline without disconnect protection.",
            markup=False,
        )
        return None
    return str(Path(executable).absolute())


@dataclass(frozen=True)
class TerminalRun:
    """One isolated execution server, never the user's or the dashboard's."""

    executable: str
    socket: str
    console: Console

    def command(self, *args: str) -> list[str]:
        return [self.executable, "-L", self.socket, *args]

    @property
    def attach(self) -> list[str]:
        # A stale viewer must not start a new server using the user's config.
        return self.command("-N", "attach-session", "-t", SESSION)

    def print_reconnect(self, env: dict[str, str]) -> None:
        prefix = ["env", "-u", "TMUX", "-u", "TMUX_PANE"]
        if "TMUX_TMPDIR" in env:
            prefix.append(f"TMUX_TMPDIR={env['TMUX_TMPDIR']}")
        else:
            prefix.extend(["-u", "TMUX_TMPDIR"])
        command = shlex.join([*prefix, *self.attach])
        self.console.print(Text(f"Reconnect: {command}"), soft_wrap=True)

    def start(self, arguments: str, receipt: str, env: dict[str, str]) -> bool:
        launch = self.command(
            "-f",
            os.devnull,
            "new-session",
            "-d",
            "-s",
            SESSION,
            sys.executable,
            "-P",
            "-m",
            "crewplane.cli.run.terminal_worker",
            arguments,
            receipt,
        )
        try:
            proc = subprocess.run(
                launch,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=COMMAND_TIMEOUT,
                check=False,
            )
        except subprocess.TimeoutExpired:
            self.console.print(
                "Timed out starting tmux. The workflow may have started."
            )
            return False
        if proc.returncode:
            message = proc.stderr.decode(errors="replace").strip()
            self.console.print(
                f"Cannot start tmux workflow: {message or proc.returncode}",
                markup=False,
            )
            return False
        return True

    def check_session(self, env: dict[str, str]) -> bool | None:
        try:
            check = subprocess.run(
                self.command("has-session", "-t", SESSION),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=COMMAND_TIMEOUT,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        return check.returncode == 0

    def watch(self, arguments: str, result: IO[bytes]) -> int:
        env = dict(os.environ)
        caller = {name: env[name] for name in TERMINAL_VARIABLES if name in env}
        env.pop("TMUX", None)
        env.pop("TMUX_PANE", None)
        # Resolve a relative socket root once, not in the reconnecting shell.
        if directory := env.pop("TMUX_TMPDIR", None):
            env["TMUX_TMPDIR"] = os.path.realpath(directory)
        launch_env = env | {CALLER_TERMINAL_ENV: json.dumps(caller)}
        if self.start(arguments, Path(result.name).name, launch_env):
            self.print_reconnect(env)
            early = self.read_completion(result)
            if early is not None:
                return early
            try:
                subprocess.run(self.attach, env=env, check=False)
            except OSError as exc:
                self.console.print(f"Cannot attach to tmux: {exc}", markup=False)

            completed = self.read_completion(result)
            if completed is not None:
                return completed

        # A detach is not a workflow result. Check again after the probe so a
        # worker that exited during it can still return its own completion.
        active = self.check_session(env)
        code = self.read_completion(result)
        if code is not None:
            return code
        if active is False:
            self.console.print(
                "No workflow result received. Check 'crewplane runs list' before retrying."
            )
        else:
            self.console.print(
                "Detached. The workflow is still running."
                if active
                else "Cannot confirm workflow status. Check the session before retrying."
            )
            self.print_reconnect(env)
        return 1

    def read_completion(self, result: IO[bytes]) -> int | None:
        result.seek(0)
        # A non-BMP character needs up to 12 bytes in ASCII-escaped JSON.
        record = result.read(TERMINAL_TAIL_CHARS * 12 + 256)
        if not record.endswith(b"\n"):
            return None
        try:
            completion = json.loads(record)
        except ValueError:
            return None
        match completion:
            case [int(code), str(output)] if type(code) is int and 0 <= code <= 255:
                self.console.print(
                    output, end="", markup=False, highlight=False, soft_wrap=True
                )
                return code
        return None


def run_in_terminal(
    executable: str,
    paths: CliWorkflowPaths,
    force: bool,
    no_live: bool,
    console: Console,
) -> int:
    """Launch exactly once; only the result channel depends on the viewer."""
    session = TerminalRun(executable, f"cp-{secrets.token_hex(8)}", console)
    data = json.dumps([str(paths.tasks), str(paths.config), force, no_live])
    arguments = base64.urlsafe_b64encode(data.encode()).decode()
    try:
        with tempfile.NamedTemporaryFile(prefix=RESULT_PREFIX, delete=False) as result:
            try:
                return session.watch(arguments, result)
            finally:
                # Clean failed starts. A late worker does not need this path
                # to run; it contains no inputs and is not a liveness flag.
                Path(result.name).unlink(missing_ok=True)
    except OSError as exc:
        console.print(f"Cannot run workflow in tmux: {exc}", markup=False)
        return 1

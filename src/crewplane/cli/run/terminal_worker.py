"""Private entry point: the tmux pane lives exactly as long as this process."""

from __future__ import annotations

import base64
import io
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import BinaryIO, override

import typer
from rich.console import Console
from rich.text import Text

from crewplane.cli.app import configure_output_encoding, run
from crewplane.cli.run.preflight import TEMPLATE_ENVIRONMENT
from crewplane.cli.run.terminal import (
    CALLER_TERMINAL_ENV,
    RESULT_PREFIX,
    TERMINAL_TAIL_CHARS,
    TERMINAL_VARIABLES,
)
from crewplane.observability.tmux.session import IN_EXECUTION_PANE


class TerminalOutput(io.StringIO):
    """Mirror the CLI console, not provider log files or dashboard output."""

    tail = ""

    @override
    def write(self, text: str, /) -> int:
        self.tail = (self.tail + text)[-TERMINAL_TAIL_CHARS:]
        return sys.stdout.write(text)

    @override
    def flush(self) -> None:
        sys.stdout.flush()

    @override
    def isatty(self) -> bool:
        return sys.stdout.isatty()

    @override
    def fileno(self) -> int:
        return sys.stdout.fileno()


def _open_result(name: str) -> BinaryIO:
    if not name.startswith(RESULT_PREFIX) or Path(name).name != name:
        raise ValueError("Invalid private result name")
    path = Path(tempfile.gettempdir()) / name
    try:
        fd = os.open(path, os.O_WRONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        # The viewer detached before this interpreter finished starting.
        return open(os.devnull, "wb")
    path.unlink(missing_ok=True)
    return os.fdopen(fd, "wb")


def _template_environment() -> dict[str, str]:
    """Keep the caller's terminal inputs separate from the worker's tmux client."""
    caller = json.loads(os.environ.pop(CALLER_TERMINAL_ENV))
    if not isinstance(caller, dict) or any(
        name not in TERMINAL_VARIABLES or not isinstance(value, str)
        for name, value in caller.items()
    ):
        raise ValueError("Invalid caller terminal environment")
    environment = dict(os.environ)
    for name in TERMINAL_VARIABLES:
        environment.pop(name, None)
    environment.update(caller)
    return environment


def _execute(arguments: str, console: Console) -> int:
    try:
        TEMPLATE_ENVIRONMENT.set(_template_environment())
        data = json.loads(base64.urlsafe_b64decode(arguments))
        match data:
            case [str(tasks), str(config), bool(force), bool(no_live)]:
                run(
                    Path(tasks),
                    Path(config),
                    force=force,
                    no_live=no_live,
                    worker_console=console,
                )
            case _:
                raise ValueError("Invalid terminal workflow arguments")
    except typer.Exit as exc:
        return exc.exit_code
    except KeyboardInterrupt:
        console.print("Interrupted.")
        return 130
    except Exception as exc:
        console.print(f"Workflow failed: {exc}", markup=False)
        return 1
    return 0


def main() -> int:
    """Run all passes inline and publish the mapped CLI result before pane exit."""
    configure_output_encoding()
    # A nested dashboard needs an ordinary client on its own socket, not
    # switch-client on the execution session or iTerm's control protocol.
    os.environ.pop("TMUX", None)
    os.environ.pop("TMUX_PANE", None)
    IN_EXECUTION_PANE.set(True)
    with _open_result(sys.argv[2]) as result:
        output = TerminalOutput()
        code = _execute(sys.argv[1], Console(file=output))
        result.write(
            json.dumps([code, Text.from_ansi(output.tail).plain]).encode() + b"\n"
        )
        return code


if __name__ == "__main__":
    sys.exit(main())

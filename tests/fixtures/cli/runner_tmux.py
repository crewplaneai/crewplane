#!/usr/bin/env python3
"""Local tmux command double. A test-owned pane server drives an independent PTY."""

from __future__ import annotations

import json
import os
import select
import signal
import sys
import time
from pathlib import Path

ROOT = Path(os.environ["RUNNER_TMUX_DIR"])
TIMEOUT = 45


def wait_for(path: Path, present: bool = True) -> None:
    deadline = time.monotonic() + TIMEOUT
    while path.exists() != present:
        if time.monotonic() > deadline:
            raise TimeoutError(path)
        time.sleep(0.02)


def run_pane(command: list[str], output: Path) -> int:
    pid, master = os.forkpty()
    if pid == 0:
        os.environ.update(
            TMUX="runner,1,0", TMUX_PANE="%0", TERM="screen", TERM_PROGRAM="iTerm.app"
        )
        os.execv(command[0], command)
    try:
        deadline = time.monotonic() + TIMEOUT
        with output.open("wb") as stream:
            while time.monotonic() < deadline:
                interrupt = ROOT / "interrupt"
                if interrupt.exists():
                    interrupt.unlink()
                    os.write(master, b"\x03")
                if select.select([master], [], [], 0.05)[0]:
                    try:
                        stream.write(os.read(master, 65536))
                        stream.flush()
                    except OSError:
                        # Linux returns EIO at the end of a PTY.
                        pass
                child, status = os.waitpid(pid, os.WNOHANG)
                if child:
                    return os.waitstatus_to_exitcode(status)
        raise TimeoutError("Worker did not finish")
    except BaseException:
        os.killpg(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
        raise
    finally:
        os.close(master)


def serve() -> int:
    wait_for(ROOT / "launch")
    socket, cwd, command, launch_env = json.loads((ROOT / "launch").read_text())
    os.environ.update(launch_env)
    os.chdir(cwd)
    active = ROOT / f"{socket}.active"
    active.touch()
    try:
        code = run_pane(command, ROOT / f"{socket}.output")
        (ROOT / f"{socket}.exit").write_text(str(code))
    finally:
        active.unlink()
    return 0


def hold_client(socket: str, active: Path, provider_gate: Path) -> None:
    def stop(signum: int, frame: object) -> None:
        del signum, frame
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    with (ROOT / "clients").open("a", encoding="utf-8") as events:
        print("attached", socket, file=events, flush=True)
        try:
            provider_gate.touch()
            wait_for(active, present=False)
        finally:
            provider_gate.unlink()
            print("released", socket, file=events, flush=True)


def command_line(socket: str, args: list[str]) -> int:
    assert not os.environ.get("TMUX") and not os.environ.get("TMUX_PANE")
    active = ROOT / f"{socket}.active"
    with (ROOT / "calls").open("a", encoding="utf-8") as records:
        records.write(json.dumps([socket, *args]) + "\n")
    match args:
        case ["-f", "/dev/null", "new-session", "-d", "-s", "workflow", *command]:
            assert command[1:3] == ["-P", "-m"]
            (ROOT / "socket-root").write_text(json.dumps(os.environ.get("TMUX_TMPDIR")))
            pending = ROOT / "pending"
            launch_env = {
                key: os.environ[key]
                for key in ("TMUX_TMPDIR", "_CREWPLANE_CALLER_TERMINAL")
                if key in os.environ
            }
            pending.write_text(json.dumps([socket, os.getcwd(), command, launch_env]))
            pending.rename(ROOT / "launch")
            wait_for(active)
        case ["-N", "attach-session", "-t", "workflow"]:
            expected = json.loads((ROOT / "socket-root").read_text())
            assert os.environ.get("TMUX_TMPDIR") == expected
            if not active.exists():
                print("no server", file=sys.stderr)
                return 1
            wait_for(active, present=False)
        case ["has-session", "-t", _]:
            return int(not active.exists())
        case ["new-session", *_]:
            active.touch()
            print("%10")
        case ["split-window", *_]:
            print("%20")
        case ["attach", "-t", _]:
            (ROOT / f"{socket}.dashboard").touch()
            if gate := os.environ.get("DASHBOARD_PROVIDER_GATE"):
                hold_client(socket, active, Path(gate))
        case ["display-message", *_, dimension]:
            print(100 if dimension == "#{pane_width}" else 24)
        case ["kill-session", "-t", session] if session != "workflow":
            active.unlink(missing_ok=True)
        case [
            "bind-key"
            | "set-option"
            | "set-window-option"
            | "select-pane"
            | "send-keys",
            *_,
        ]:
            pass
        case _:
            raise ValueError(f"Unexpected command: {args}")
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--serve"]:
        sys.exit(serve())
    assert sys.argv[1] == "-L"
    sys.exit(command_line(sys.argv[2], sys.argv[3:]))

"""Exercise the installed command with a controlling terminal, not CliRunner."""

from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from tests.helpers.execution_environment import (
    build_execution_environment,
    validation_tool_path,
)
from tests.helpers.platforms import requires_posix
from tests.helpers.processes import kill_process_group
from tests.integration.cli.repeat_force_run_support import RepeatProject, create_project
from tests.integration.cli.workflow_runner_support import (
    result_directories,
    run_directories,
)

pytestmark = requires_posix
FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "cli"
TIMEOUT = 35
TTY_CHILD = (
    "import fcntl,os,sys,termios; fcntl.ioctl(0, termios.TIOCSCTTY, 0); "
    "os.execv(sys.argv[1],sys.argv[1:])"
)


def wait_for(ready: Callable[[], bool]) -> None:
    deadline = time.monotonic() + TIMEOUT
    while not ready():
        if time.monotonic() >= deadline:
            pytest.fail("Timed out waiting for the CLI or provider")
        time.sleep(0.02)


class Viewer:
    def __init__(self, process: subprocess.Popen[bytes], master: int):
        self.process = process
        self.master = master
        self.output = bytearray()

    def drain(self) -> None:
        if self.master < 0:
            return
        while True:
            try:
                chunk = os.read(self.master, 65536)
            except OSError:
                break
            if not chunk:
                break
            self.output.extend(chunk)

    def close(self) -> None:
        if self.master >= 0:
            os.close(self.master)
            self.master = -1

    def wait(self) -> int:
        def exited() -> bool:
            self.drain()
            return self.process.poll() is not None

        wait_for(exited)
        self.drain()
        return self.process.wait(timeout=1)


@contextmanager
def viewer(project: Path, env: dict[str, str], *options: str) -> Iterator[Viewer]:
    executable = Path(sys.executable).with_name("crewplane")
    master, slave = os.openpty()
    os.set_blocking(master, False)
    with subprocess.Popen(
        [sys.executable, "-c", TTY_CHILD, str(executable), "run", *options],
        cwd=project,
        env=env,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        start_new_session=True,
    ) as process:
        os.close(slave)
        client = Viewer(process, master)
        try:
            yield client
        finally:
            client.close()
            if process.poll() is None:
                kill_process_group(process.pid)
                process.wait(timeout=5)


def environment(root: Path) -> dict[str, str]:
    path = os.pathsep.join(
        [str(root), str(Path(sys.executable).parent), validation_tool_path(os.environ)]
    )
    return build_execution_environment(
        root,
        path,
        {
            "RUNNER_TMUX_DIR": str(root),
            "TERM": "xterm-256color",
            "TMUX": "user,1,0",
            "TMUX_PANE": "%1",
        },
    )


@contextmanager
def pane_server(env: dict[str, str]) -> Iterator[Path]:
    root = Path(env["RUNNER_TMUX_DIR"])
    fixture = FIXTURES / "runner_tmux.py"
    shutil.copyfile(fixture, root / "tmux").chmod(0o700)
    with subprocess.Popen(
        [sys.executable, str(fixture), "--serve"], env=env, start_new_session=True
    ) as server:
        try:
            yield root
            assert server.wait(timeout=TIMEOUT) == 0
        finally:
            if server.poll() is None:
                kill_process_group(server.pid)
                server.wait(timeout=5)


def use_gated_provider(case: RepeatProject) -> None:
    case.config["settings"]["integrations"] = {}
    case.config["settings"]["workspace"] = {"enabled": False}
    case.config["agents"]["alpha"] = {
        "cli_cmd": [sys.executable, str(FIXTURES / "gated_provider.py")],
        "default_model": "test",
        "prompt_transport": "stdin",
    }
    case.prompts["node0"] = "GATE_FIRST"


def gated_workflow(project: Path, fail: bool) -> None:
    case = create_project(project, count=None, node_count=2)
    use_gated_provider(case)
    case.prompts["node1"] = "NEXT"
    case.write()
    if fail:
        (project / "fail-second").touch()


def runner_label(client: Viewer) -> str | None:
    match = re.search(rb"-L (cp-[0-9a-f]{16}) ", client.output)
    return match[1].decode() if match else None


def started(client: Viewer, project: Path) -> str:
    def ready() -> bool:
        client.drain()
        assert client.process.poll() is None, bytes(client.output)
        return (project / "first.started").exists() and b"Reconnect:" in client.output

    wait_for(ready)
    label = runner_label(client)
    assert label is not None, client.output
    return label


def check_records(project: Path, run: Path, expected: str) -> None:
    assert run_directories(project) == [run]
    record = json.loads((run / "manifests" / "run.json").read_text())
    assert record["status"] == expected
    assert f"- Status: {expected}" in (run / "logs" / "summary.md").read_text()
    invocations = (project / "invocations").read_text().splitlines()
    assert invocations == (
        ["first"] if expected == "cancelled" else ["first", "second"]
    )
    state = project / ".crewplane"
    results = state / "execution-results" / run.name
    assert (results / "node0-result.md").is_file() == (expected != "cancelled")
    assert (results / "node1-result.md").is_file() == (expected == "succeeded")
    assert not list((state / "locks").glob("*.lock"))


@pytest.mark.race
@pytest.mark.parametrize(
    "live,hangup,status,code",
    [
        (False, True, "succeeded", 0),
        (False, True, "failed", 1),
        (False, False, "failed", 1),
        (False, False, "cancelled", 130),
        (True, True, "succeeded", 0),
        (True, False, "cancelled", 130),
    ],
)
def test_workflow_owns_its_lifetime(
    tmp_path: Path, live: bool, hangup: bool, status: str, code: int
) -> None:
    project = tmp_path / "quotes' $0 #{window_id} ;"
    env = environment(tmp_path)
    gated_workflow(project, status == "failed")
    options = () if live else ("--no-live",)
    user_session = tmp_path / "user.active"
    user_session.touch()
    with pane_server(env) as root, viewer(project, env, *options) as client:
        socket = started(client, project)
        (run,) = run_directories(project)
        assert socket != "user" and (root / f"{socket}.active").exists()
        assert not list(Path(env["TMPDIR"]).glob("crewplane-result-*"))
        dashboards = list(root.glob("*.dashboard"))
        assert len(dashboards) == int(live)
        if hangup:
            client.close()
            assert client.wait() != 0
            assert (root / f"{socket}.active").exists()
        if status == "cancelled" and not live:
            (root / "interrupt").touch()
        elif status == "cancelled":
            quit_file = Path(env["TMPDIR"]) / dashboards[0].stem / "quit-requested.txt"
            quit_file.write_text("1")
        else:
            (project / "release").touch()
        if not hangup:
            assert client.wait() == code, client.output
            assert b"Run Summary:" in client.output
            assert b"PRIVATE_PROVIDER_LOG_MARKER" not in client.output
    assert (root / f"{socket}.exit").read_text() == str(code)
    assert list(root.glob("*.active")) == [user_session]
    check_records(project, run, status)


def test_hosted_templates_match_the_calling_terminal(tmp_path: Path) -> None:
    case = create_project(tmp_path / "project", count=None, node_count=1)
    case.prompts["node0"] = (
        "Caller {{env:TERM}} {{env:TMUX}} {{env:TMUX_PANE}} {{env:TMUX_TMPDIR}}"
    )
    case.write()
    env = environment(tmp_path)
    env["TMUX_TMPDIR"] = "sockets"
    (case.root / "sockets").mkdir()
    with pane_server(env), viewer(case.root, env, "--no-live") as client:
        assert client.wait() == 0, client.output

    (results,) = result_directories(case.root)
    prompt = (results / "node0-result.md").read_text(encoding="utf-8")
    assert "Caller xterm-256color user,1,0 %1 sockets" in prompt
    preview = subprocess.run(
        [Path(sys.executable).with_name("crewplane"), "run", "--dry-run", "--no-live"],
        cwd=case.root,
        env=env,
        capture_output=True,
        timeout=TIMEOUT,
        check=True,
    )
    assert b"Resume advisory: would_skip" in preview.stdout


def test_hosted_templates_reject_variables_only_set_by_tmux(tmp_path: Path) -> None:
    case = create_project(tmp_path / "project", count=None, node_count=1)
    case.prompts["node0"] = "Caller {{env:TERM_PROGRAM}}"
    case.write()
    env = environment(tmp_path)
    env.pop("TERM_PROGRAM", None)
    with pane_server(env), viewer(case.root, env, "--no-live") as client:
        assert client.wait() == 1, client.output
    assert b"Environment variable not set: TERM_PROGRAM" in client.output
    assert not case.manifests()


def test_one_terminal_for_all_passes(tmp_path: Path) -> None:
    case = create_project(tmp_path / "project", count=2, node_count=1)
    env = environment(tmp_path)
    with pane_server(env) as root, viewer(case.root, env, "--no-live") as client:
        assert client.wait() == 0, client.output
    assert client.output.count(b"Run Summary:") == 2
    assert client.output.count(b"\x1b[1;36mRun Summary: Repeat\x1b[0m") == 2
    assert len(case.manifests()) == 2
    assert (root / "calls").read_text().count('"new-session"') == 1


@contextmanager
def native_probe(env: dict[str, str]) -> Iterator[list[str]]:
    tmux = shutil.which("tmux")
    if tmux is None:
        pytest.skip("Native tmux not installed")
    probe = [tmux, "-L", "test-" + secrets.token_hex(6)]
    result = subprocess.run(
        [
            *probe,
            "-f",
            os.devnull,
            "new-session",
            "-d",
            "-s",
            "existing",
            sys.executable,
            "-c",
            "import time; time.sleep(90)",
        ],
        capture_output=True,
        timeout=10,
        env=env,
    )
    if result.returncode:
        pytest.skip(f"Cannot create private tmux session: {result.stderr!r}")
    try:
        yield probe
    finally:
        subprocess.run([*probe, "kill-session", "-t", "existing"], timeout=10, env=env)


def runner_active(runner: list[str], env: dict[str, str]) -> bool:
    response = subprocess.run(
        [*runner, "has-session", "-t", "workflow"],
        env=env,
        timeout=5,
        capture_output=True,
    )
    return response.returncode == 0


@contextmanager
def gated_runner(
    project: Path, env: dict[str, str], tmux: str
) -> Iterator[tuple[Viewer, list[str]]]:
    with viewer(project, env, "--no-live") as client:
        try:
            yield client, [tmux, "-L", started(client, project)]
        except BaseException:
            # A failed assertion must not leave a detached controller or provider.
            (project / "release").touch()
            client.drain()
            if label := runner_label(client):
                runner = [tmux, "-L", label]
                deadline = time.monotonic() + 5
                while runner_active(runner, env):
                    if time.monotonic() >= deadline:
                        subprocess.run(
                            [*runner, "kill-session", "-t", "workflow"],
                            env=env,
                            timeout=5,
                        )
                        break
                    time.sleep(0.05)
            raise


@pytest.mark.race
def test_native_tmux_survives_hangup_then_closes(tmp_path: Path) -> None:
    env = environment(tmp_path)
    project = tmp_path / "project"
    gated_workflow(project, False)
    with (
        native_probe(env) as probe,
        gated_runner(project, env, probe[0]) as (client, runner),
    ):
        (run,) = run_directories(project)
        client.close()
        assert client.wait() != 0
        assert runner_active(runner, env)
        (project / "release").touch()
        wait_for(lambda: not runner_active(runner, env))
        check_records(project, run, "succeeded")
        assert (
            subprocess.run(
                [*probe, "has-session", "-t", "existing"], env=env, timeout=5
            ).returncode
            == 0
        )


@pytest.mark.race
def test_failed_hangup_assertion_releases_runner(tmp_path: Path) -> None:
    project = tmp_path / "project"
    env = environment(tmp_path)
    del env["TMUX"], env["TMUX_PANE"]
    gated_workflow(project, False)
    other = tmp_path / "user.active"
    other.touch()
    with pane_server(env) as root:
        with (
            pytest.raises(AssertionError, match="after hangup"),
            gated_runner(project, env, str(root / "tmux")) as (client, runner),
        ):
            (run,) = run_directories(project)
            client.close()
            assert client.wait() != 0
            assert runner_active(runner, env)
            raise AssertionError("after hangup")
        assert not runner_active(runner, env)
        assert other.exists()
        check_records(project, run, "succeeded")


@pytest.mark.parametrize("custom_directory", [False, True])
def test_late_reconnect_uses_launch_directory_and_never_starts_server(
    tmp_path: Path, custom_directory: bool
) -> None:
    case = create_project(tmp_path / "project", count=None, node_count=1)
    env = environment(tmp_path)
    if custom_directory:
        env["TMUX_TMPDIR"] = "socket 'root $"
        (case.root / env["TMUX_TMPDIR"]).mkdir()
    with pane_server(env) as root, viewer(case.root, env, "--no-live") as client:
        assert client.wait() == 0, client.output
    expected = (
        str((case.root / env["TMUX_TMPDIR"]).resolve()) if custom_directory else None
    )
    assert json.loads((root / "socket-root").read_text()) == expected
    reconnect = bytes(client.output).decode().split("Reconnect: ", 1)[1].splitlines()[0]
    env["TMUX_TMPDIR"] = str(tmp_path / "different")
    result = subprocess.run(
        shlex.split(reconnect), cwd=tmp_path, env=env, timeout=5, capture_output=True
    )
    assert result.returncode == 1
    assert result.stderr.strip() == b"no server"
    assert (root / "calls").read_text().count('"new-session"') == 1


@pytest.mark.parametrize("force", [False, True])
def test_worker_honors_skip_and_force(tmp_path: Path, force: bool) -> None:
    case = create_project(tmp_path / "project", count=None, node_count=1)
    assert case.run("--no-live").exit_code == 0
    env = environment(tmp_path)
    extra = ("--force",) if force else ()
    with pane_server(env), viewer(case.root, env, "--no-live", *extra) as client:
        assert client.wait() == 0, client.output
    assert (b"Identical context detected" in client.output) is not force
    assert len(case.manifests()) == (2 if force else 1)


@pytest.mark.race
def test_retaining_dashboard_releases_client_between_passes(tmp_path: Path) -> None:
    case = create_project(tmp_path / "project", count=2, node_count=1)
    use_gated_provider(case)
    case.config["settings"]["integrations"]["ui"] = {
        "implementation": "tmux",
        "options": {"auto_close_session": False},
    }
    case.write()
    env = environment(tmp_path)
    env["DASHBOARD_PROVIDER_GATE"] = str(case.root / "release")
    with pane_server(env) as root, viewer(case.root, env) as client:
        assert client.wait() == 0, client.output
    dashboards = {path.stem for path in root.glob("*.dashboard")}
    assert len(dashboards) == 2
    assert {path.stem for path in root.glob("*.active")} == dashboards
    events = (root / "clients").read_text().splitlines()
    assert [event.split()[0] for event in events] == [
        "attached",
        "released",
        "attached",
        "released",
    ]
    assert events[1] == events[0].replace("attached", "released")
    assert events[3] == events[2].replace("attached", "released")
    assert client.output.count(b"Run Summary:") == 2

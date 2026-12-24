"""Recognize narrowly scoped pytest observations in Codex command completions."""

import json
import re
import shlex
from collections.abc import Iterator
from dataclasses import dataclass
from io import BytesIO
from typing import BinaryIO

from crewplane.architecture.contracts import CommandResult, JsonObject
from crewplane.architecture.contracts.checks import (
    MAX_CHECK_BYTES,
    MAX_CHECKS,
    MAX_TARGETS,
    CheckCapture,
    CheckObservation,
    normalized_selector,
    target_digest,
)

STREAM_LIMIT = 8 * 1024 * 1024
EVENT_LIMIT = 256 * 1024
_COMMAND_LIMIT = 16 * 1024
_MAX_EVENT_ID_LENGTH = 96
_MAX_TARGET_NAME_LENGTH = 96
_VALUE_OPTIONS = (
    "--profile",
    "--coverage",
    "--workers",
    "--timeout",
    "--maxfail",
    "--junitxml",
    "--basetemp",
)
_FLAG_OPTIONS = (
    "-q",
    "-qq",
    "-v",
    "-vv",
    "-x",
    "-s",
    "--disable-warnings",
    "--no-header",
    "--no-summary",
    "--strict-markers",
)
_ENV_PREFIX = re.compile(r"env(?:\s|$)|[A-Za-z_]\w*=")
_SHELL = re.compile(r"(?:/[\w./-]+/)?(?:bash|zsh|sh)[ \t]+-l?c[ \t]+")
_WRAPPER = re.compile(
    r"(?P<run>[^;&|\n<>]+) > (?P<log>/tmp/[\w.-]+) 2>&1; "
    r"(?P<var>result|status|rc)=\$\?; tail -(?:n )?\d+ (?P=log); exit \$(?P=var)"
)
_PYTHON = re.compile(r"python(?:3(?:\.\d+)?)?")
_TARGET = re.compile(
    r"(?:\./)?(?:[\w.-]+/)*(test_\w+|\w+_test)\.py(?:::[A-Za-z_]\w*)*", re.ASCII
)
_SUMMARY = re.compile(r"(?P<counts>.+) in [0-9]+(?:\.[0-9]+)?s(?: \([\d:]+\))?")
_COUNT = re.compile(r"(\d{1,9}) (passed|failed|skipped|errors?|warnings?|deselected)")


def capture_checks(result: CommandResult) -> CheckCapture | None:
    """Borrow only stdout. A broken capture never changes final-message handling."""
    if result.returncode:
        return None
    try:
        if result.stdout_path is not None:
            with result.stdout_path.open("rb") as stream:
                return _capture(stream)
        if len(result.stdout_text) > STREAM_LIMIT:
            return CheckCapture(incomplete=True)
        return _capture(BytesIO(result.stdout_text.encode()))
    except (OSError, ValueError, RecursionError):
        return CheckCapture(incomplete=True)


def _lines(stream: BinaryIO) -> Iterator[bytes]:
    remaining = STREAM_LIMIT

    def read_chunk() -> bytes:
        nonlocal remaining
        chunk = stream.readline(min(remaining, EVENT_LIMIT) + 1)
        remaining -= len(chunk)
        if remaining < 0:
            raise ValueError("Check stream exceeds limit.")
        return chunk

    while line := read_chunk():
        if len(line) <= EVENT_LIMIT:
            yield line
            continue
        while line and not line.endswith(b"\n"):
            line = read_chunk()
        yield b""


def _capture(stream: BinaryIO) -> CheckCapture | None:
    observations: list[CheckObservation] = []
    incomplete = False
    pending: set[str] = set()
    for ordinal, line in enumerate(_lines(stream), 1):
        try:
            event = _process_event(line, ordinal, pending)
        except (ValueError, RecursionError):
            incomplete = True
            continue
        if event is not None:
            observations.append(event)
            if len(observations) > MAX_CHECKS:
                _evict_observation(observations)
                incomplete = True
    # Reserve space for the capture envelope, separators and accepted attempt numbers.
    while (
        sum(len(item.model_dump_json()) for item in observations)
        > MAX_CHECK_BYTES - 128
    ):
        _evict_observation(observations)
        incomplete = True
    incomplete = incomplete or bool(pending)
    if not observations and not incomplete:
        return None
    return CheckCapture(observations=tuple(observations), incomplete=incomplete)


def _process_event(
    line: bytes, ordinal: int, pending: set[str]
) -> CheckObservation | None:
    record = json.loads(line.decode("utf-8"))
    if not isinstance(record, dict):
        raise ValueError("Invalid event")
    item = record.get("item")
    if not isinstance(item, dict) or item.get("type") != "command_execution":
        return None
    event_type = record.get("type")
    if event_type not in ("item.started", "item.completed"):
        return None
    command = item.get("command")
    if not isinstance(command, str):
        return None
    arguments = _test_arguments(command)
    if arguments is None:
        return None

    event_id = item.get("id")
    if event_type == "item.started":
        if (
            not isinstance(event_id, str)
            or len(event_id) > _MAX_EVENT_ID_LENGTH
            or len(pending) >= MAX_CHECKS
        ):
            raise ValueError("Cannot track pending check")
        pending.add(event_id)
        return None

    observation = _observation(item, ordinal, arguments)
    if isinstance(event_id, str):
        pending.discard(event_id)
    return observation


def _evict_observation(observations: list[CheckObservation]) -> None:
    """Retain the first failure and the most recent rechecks for reporting."""
    observations.pop(1 if observations[0].result == "failed" else 0)


@dataclass(frozen=True)
class _TestArguments:
    selectors: list[str]
    filtered: bool


def _observation(
    item: JsonObject, ordinal: int, arguments: _TestArguments
) -> CheckObservation:
    code, counts = _validate_completion(item)
    filtered = arguments.filtered or bool(counts.get("deselected"))
    skipped = counts.get("skipped", 0)
    passed = counts.get("passed", 0)
    names, selector = (
        _check_targets(arguments.selectors) if not filtered else ((), None)
    )
    return CheckObservation(
        targets=names,
        target_sha256=target_digest(selector) if selector else None,
        ordinal=ordinal,
        incomplete=selector is None or bool(skipped),
        result="failed" if code else "passed" if passed else "skipped",
        passed=passed,
        failed=counts.get("failed", 0),
        skipped=skipped,
        errors=counts.get("error", 0),
    )


def _validate_completion(item: JsonObject) -> tuple[int, dict[str, int]]:
    output, code = item.get("aggregated_output"), item.get("exit_code")
    if (
        not isinstance(output, str)
        or type(code) is not int
        or code not in (0, 1)
        or item.get("status") != ("completed" if code == 0 else "failed")
    ):
        raise ValueError("Incomplete command")
    counts = _counts(output)
    if bool(code) != bool(counts.get("failed") or counts.get("error")):
        raise ValueError("Exit and summary disagree")
    return code, counts


def _check_targets(selectors: list[str]) -> tuple[tuple[str, ...], str | None]:
    """Only a single unfiltered, relative test selector can establish identity."""
    names: dict[str, None] = {}
    for raw in selectors:
        path = normalized_selector(raw)
        match = _TARGET.fullmatch(path)
        if not match or ".." in path.split("/"):
            return (), None
        name = path.rsplit("::", 1)[-1] if "::" in path else match[1]
        if not name.startswith("test_") or len(name) > _MAX_TARGET_NAME_LENGTH:
            return (), None
        if len(selectors) == 1 and "::" in path:
            return (name,), path
        if len(names) < MAX_TARGETS:
            names[name] = None
    return tuple(names), None


def _runner_arguments(args: list[str]) -> list[str] | None:
    if args[:2] == ["uv", "run"]:
        args = args[2:]
        if args[:1] == ["--locked"]:
            args = args[1:]
        if args[:2] == ["--extra", "dev"]:
            args = args[2:]
    if not args:
        return None
    runner = args[0]
    if runner.startswith("./.venv/bin/"):
        runner = runner.removeprefix("./")
    if runner in ("pytest", ".venv/bin/pytest"):
        return args[1:]
    if runner.endswith("/pytest"):
        raise ValueError("Unsupported pytest executable path")
    if _PYTHON.fullmatch(runner.rsplit("/", 1)[-1]):
        if args[1:3] == ["-m", "pytest"]:
            return args[3:]
        if len(args) > 1 and args[1].removeprefix("./") == "scripts/run_tests.py":
            return args[2:]
    return None


def _contains_test_command(script: str) -> bool:
    """Recognize possible rechecks without attributing the shell's exit to them."""
    lexer = shlex.shlex(script, posix=True, punctuation_chars=";&|\n\r<>")
    lexer.whitespace = " \t"
    lexer.whitespace_split = True
    args: list[str] = []
    for word in lexer:
        if re.fullmatch(r"[;&|\n\r]+", word):
            if _runner_arguments(args) is not None:
                return True
            args.clear()
        elif args or not _ENV_PREFIX.match(word):
            args.append(word)
    return _runner_arguments(args) is not None


def _test_arguments(command: str) -> _TestArguments | None:
    if "pytest" not in command and "run_tests.py" not in command:
        return None
    script = _test_script(command)
    if script is None:
        return None
    args = _runner_arguments(shlex.split(script))
    return _parse_test_options(args) if args is not None else None


def _test_script(command: str) -> str | None:
    shell = _SHELL.match(command)
    script = command[shell.end() :] if shell else command
    unsupported_shell = False
    if shell:
        quoted = re.fullmatch(r"'([^']*)'", script)
        if quoted:
            script = quoted[1]
        else:
            unsupported_shell = True
            script = " ".join(shlex.split(script[:_COMMAND_LIMIT]))
    if not unsupported_shell and (wrapper := _WRAPPER.fullmatch(script)):
        script = wrapper["run"]
    prefix = script[:_COMMAND_LIMIT]
    if (
        unsupported_shell
        or prefix != script
        or re.search(r"[;&|<>\n\r$`#]", prefix)
        or _ENV_PREFIX.match(prefix.lstrip())
    ):
        if _contains_test_command(prefix):
            raise ValueError("Oversized or unsupported test command")
        return None
    return script


def _parse_test_options(args: list[str]) -> _TestArguments:
    targets = []
    filtered = False
    values = iter(args)
    for token in values:
        if option := re.fullmatch(r"-[qvxs]*k(.*)", token):
            filtered = True
            if not option[1]:
                next(values, None)
        elif token == "-m":
            filtered = True
            next(values, None)
        elif token in _VALUE_OPTIONS:
            next(values, None)
        elif token in _FLAG_OPTIONS:
            continue
        elif token.startswith("-"):
            # Unknown options can consume a test-looking value as a private argument.
            raise ValueError("Unsupported test command option")
        else:
            targets.append(token)
    return _TestArguments(targets, filtered)


def _counts(output: str) -> dict[str, int]:
    last = output.rstrip().rsplit("\n", 1)[-1].strip("= ")
    summary = _SUMMARY.fullmatch(last)
    if not summary:
        raise ValueError("Missing terminal pytest summary")
    counts = {}
    for value in summary["counts"].split(", "):
        part = _COUNT.fullmatch(value)
        if not part or part[2].removesuffix("s") in counts:
            raise ValueError("Unrecognized or duplicate pytest count")
        counts[part[2].removesuffix("s")] = int(part[1])
    return counts

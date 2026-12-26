"""Run-local recovery receipts and serialized execution/learning summary updates."""

import json
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from crewplane.architecture.contracts.run_summary import split_learning_summary
from crewplane.architecture.safe_file_paths import is_safe_relative_path
from crewplane.architecture.safe_file_reads import (
    open_regular_file,
    read_contained_bytes,
)
from crewplane.architecture.safe_files import (
    contained_directory,
    ensure_contained_directory,
    ensure_single_link_regular_file,
)
from crewplane.artifacts.atomic import (
    atomic_write_bytes,
    atomic_write_json_if_absent,
    json_bytes,
)
from crewplane.core.memory.learning import LearningIdentity, LearningOutcome

from ..naming import run_summary_relative_path

RECEIPT = "memory-learning.json"
JOURNAL = "memory-write.json"
REPORT_LIMIT = 16 * 1024**2
_SUMMARY_LOCATOR = "manifests/memory/summary-path.json"
_ATTEMPT_PATH = "manifests/memory/learning-attempt.json"
_METADATA_LIMIT_BYTES = 16 * 1024
_SUMMARY_LOCK_TIMEOUT_SECONDS = 10
_SUMMARY_LOCK_POLL_INTERVAL_SECONDS = 0.025


def _check_summary_locator(relative: str) -> None:
    if not is_safe_relative_path(relative):
        raise ValueError("The learning summary locator is outside the original run.")


def summary_locator(stages: Path, summary: Path) -> str:
    """Return a safe POSIX locator relative to the original run's stages.

    Raise ValueError if the summary cannot be represented by such a locator.
    """
    relative = summary.absolute().relative_to(stages.absolute()).as_posix()
    _check_summary_locator(relative)
    return relative


def bind_summary_path(stages: Path, relative: str) -> None:
    """Record a non-default locator without replacing an existing binding.

    The default path needs no locator file. The metadata directory must exist
    for a non-default binding; an existing binding raises FileExistsError.
    """
    if relative != run_summary_relative_path().as_posix():
        atomic_write_json_if_absent(
            stages / _SUMMARY_LOCATOR, relative, ensure_parent=False
        )


def retained_summary_path(stages: Path) -> Path:
    """Resolve the saved locator or use the default if its metadata is absent."""
    return recorded_summary_path(stages) or stages / run_summary_relative_path()


def recorded_summary_path(stages: Path) -> Path | None:
    """Return the recorded path without inferring a default or checking existence."""
    try:
        locator = json.loads(
            read_contained_bytes(stages, _SUMMARY_LOCATOR, _METADATA_LIMIT_BYTES)
        )
    except FileNotFoundError:
        return None
    if not isinstance(locator, str):
        raise ValueError("Malformed learning summary locator.")
    _check_summary_locator(locator)
    return stages / locator


def bind_attempt(stages: Path, identity: LearningIdentity) -> None:
    """Persist the attempt identity in the existing metadata directory.

    An existing binding raises FileExistsError and is not replaced.
    """
    atomic_write_json_if_absent(
        stages / _ATTEMPT_PATH,
        identity.model_dump(mode="json"),
        ensure_parent=False,
    )


def read_attempt(stages: Path) -> LearningIdentity:
    """Read and validate the attempt identity, raising FileNotFoundError if absent."""
    return LearningIdentity.model_validate_json(
        read_contained_bytes(stages, _ATTEMPT_PATH, _METADATA_LIMIT_BYTES)
    )


def save_outcome(result_dir: Path, outcome: LearningOutcome) -> None:
    """Atomically write or replace the learning receipt in the existing result directory."""
    payload = json_bytes(outcome.payload())
    if len(payload) > REPORT_LIMIT:
        raise ValueError(
            f"Learning receipt exceeds the {REPORT_LIMIT}-byte read limit."
        )
    atomic_write_bytes(result_dir / RECEIPT, payload, ensure_parent=False)


def read_outcome(result_dir: Path) -> LearningOutcome | None:
    """Read the learning receipt, returning None if it is absent.

    Invalid payloads, including inconsistent counts or delivery fields, raise
    ValueError instead of being treated as absent.
    """
    try:
        payload = read_contained_bytes(result_dir, RECEIPT, REPORT_LIMIT)
    except FileNotFoundError:
        return None
    return decode_outcome(payload)


def decode_outcome(payload: bytes) -> LearningOutcome:
    """Validate the receipt and its derived fields from protected bytes."""
    data = json.loads(payload)
    if not isinstance(data, dict):
        raise ValueError("Malformed learning receipt.")
    fields = {k: v for k, v in data.items() if k in LearningOutcome.model_fields}
    outcome = LearningOutcome.model_validate(fields)
    if outcome.payload() != data:
        raise ValueError("Learning receipt counts or delivery fields disagree.")
    return outcome


if sys.platform != "win32":
    import fcntl as _fcntl

    def _acquire_summary_lock(descriptor: int) -> None:
        deadline = time.monotonic() + _SUMMARY_LOCK_TIMEOUT_SECONDS
        while True:
            try:
                _fcntl.flock(descriptor, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                return
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        "Timed out publishing the run summary."
                    ) from None
                time.sleep(_SUMMARY_LOCK_POLL_INTERVAL_SECONDS)


@contextmanager
def _summary_lock(path: Path) -> Iterator[None]:
    if sys.platform != "win32":
        lock = ensure_single_link_regular_file(path.with_name(".summary.lock"))
        with open_regular_file(lock) as descriptor:
            _acquire_summary_lock(descriptor)
            yield
    else:
        # Native Windows does not run the POSIX learning writer. Ordinary
        # execution-only history keeps its existing atomic summary publication.
        yield


def merge_summary(
    path: Path,
    execution: str | None = None,
    learning: str | None = None,
    expected_learning: str | None = None,
    stages: Path | None = None,
) -> Path:
    """Atomically update execution and learning text and return the summary path.

    Pass None to retain a section or an empty string to clear it. If a supplied
    expected_learning differs from the current learning section, return the
    path without publishing. A missing summary raises FileNotFoundError unless
    execution text is supplied and the directory is eligible for publication.

    If stages is supplied, validate the locator and require a safe existing
    directory for nested paths, except when writing the default execution summary.
    """
    if stages is not None:
        _prepare_summary_directory(
            stages, path, writing_execution=execution is not None
        )
    with _summary_lock(path):
        current = _read_existing_summary(path, allow_missing=execution is not None)
        old_execution, old_learning = split_learning_summary(current)
        if expected_learning is not None and old_learning != expected_learning:
            return path
        merged = (
            (old_execution if execution is None else execution)
            + (old_learning if learning is None else learning)
        ).encode("utf-8")
        if len(merged) > REPORT_LIMIT:
            raise ValueError("The merged run summary exceeds the report byte limit.")
        return atomic_write_bytes(path, merged, ensure_parent=False)


def _prepare_summary_directory(
    stages: Path, path: Path, writing_execution: bool
) -> None:
    relative = summary_locator(stages, path)
    parent = Path(relative).parent
    if parent == Path("."):
        return
    if writing_execution and relative == run_summary_relative_path().as_posix():
        ensure_contained_directory(stages, parent.as_posix())
        return
    if contained_directory(stages, parent.as_posix()) is None:
        raise ValueError("The original summary directory is unavailable or unsafe.")


def _read_existing_summary(path: Path, allow_missing: bool) -> str:
    try:
        return read_contained_bytes(path.parent, path.name, REPORT_LIMIT).decode()
    except FileNotFoundError:
        if not allow_missing:
            raise
        return ""

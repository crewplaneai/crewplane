"""Run-local recovery receipts and serialized execution/learning summary updates."""

import json
import os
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
    ensure_single_link_regular_file,
)
from crewplane.artifacts.atomic import (
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_json_if_absent,
)
from crewplane.core.memory.learning import LearningIdentity, LearningOutcome

from ..naming import run_summary_relative_path

RECEIPT = "memory-learning.json"
JOURNAL = "memory-write.json"
REPORT_LIMIT = 16 * 1024**2
_SUMMARY_LOCATOR = "manifests/memory/summary-path.json"


def _check_summary_locator(relative: str) -> None:
    if not is_safe_relative_path(relative):
        raise ValueError("The learning summary locator is outside the original run.")


def summary_locator(stages: Path, summary: Path) -> str:
    relative = summary.absolute().relative_to(stages.absolute()).as_posix()
    _check_summary_locator(relative)
    return relative


def bind_summary_path(stages: Path, relative: str) -> None:
    if relative != run_summary_relative_path().as_posix():
        atomic_write_json_if_absent(
            stages / _SUMMARY_LOCATOR, relative, ensure_parent=False
        )


def retained_summary_path(stages: Path) -> Path:
    try:
        locator = json.loads(read_contained_bytes(stages, _SUMMARY_LOCATOR, 16384))
    except FileNotFoundError:
        return stages / run_summary_relative_path()
    if not isinstance(locator, str):
        raise ValueError("Malformed learning summary locator.")
    _check_summary_locator(locator)
    return stages / locator


def bind_attempt(stages: Path, identity: LearningIdentity) -> None:
    atomic_write_json_if_absent(
        stages / "manifests/memory/learning-attempt.json",
        identity.model_dump(mode="json"),
        ensure_parent=False,
    )


def read_attempt(stages: Path) -> LearningIdentity:
    return LearningIdentity.model_validate_json(
        read_contained_bytes(stages, "manifests/memory/learning-attempt.json", 16384)
    )


def save_outcome(result_dir: Path, outcome: LearningOutcome) -> None:
    atomic_write_json(result_dir / RECEIPT, outcome.payload(), ensure_parent=False)


def read_outcome(result_dir: Path) -> LearningOutcome | None:
    try:
        data = json.loads(read_contained_bytes(result_dir, RECEIPT, REPORT_LIMIT))
    except FileNotFoundError:
        return None
    if not isinstance(data, dict):
        raise ValueError("Malformed learning receipt.")
    fields = {k: v for k, v in data.items() if k in LearningOutcome.model_fields}
    outcome = LearningOutcome.model_validate(fields)
    if outcome.payload() != data:
        raise ValueError("Learning receipt counts or delivery fields disagree.")
    return outcome


@contextmanager
def _summary_lock(path: Path) -> Iterator[None]:
    if os.name == "nt":
        # Native Windows does not run the POSIX learning writer. Ordinary
        # execution-only history keeps its existing atomic summary publication.
        yield
        return
    import fcntl

    lock = ensure_single_link_regular_file(path.with_name(".summary.lock"))
    with open_regular_file(lock) as descriptor:
        deadline = time.monotonic() + 10
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        "Timed out publishing the run summary."
                    ) from None
                time.sleep(0.025)
        yield


def merge_summary(
    path: Path,
    execution: str | None = None,
    learning: str | None = None,
    expected_learning: str | None = None,
    stages: Path | None = None,
) -> Path:
    if stages is not None:
        relative = summary_locator(stages, path)
        parent = Path(relative).parent
        if (
            parent != Path(".")
            and (
                execution is None or relative != run_summary_relative_path().as_posix()
            )
            and contained_directory(stages, parent.as_posix()) is None
        ):
            raise ValueError("The original summary directory is unavailable or unsafe.")
    with _summary_lock(path):
        try:
            current = read_contained_bytes(
                path.parent, path.name, REPORT_LIMIT
            ).decode()
        except FileNotFoundError:
            if execution is None:
                raise
            current = ""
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

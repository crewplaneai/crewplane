from __future__ import annotations

import json
import stat
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from pydantic import ValidationError

from crewplane.architecture.safe_file_reads import read_contained_bytes
from crewplane.architecture.safe_files import (
    is_single_link_regular_file,
    path_has_symlink_component,
    relative_path_has_symlink,
    resolved_path_is_contained,
)
from crewplane.core.execution_state import RunManifest
from crewplane.core.state_paths import (
    EXECUTION_RESULTS_DIR_NAME,
    EXECUTION_STAGES_DIR_NAME,
)

from .naming import run_manifest_relative_path, validate_run_key_name


@dataclass(frozen=True)
class RunHistoryRecord:
    manifest: RunManifest
    manifest_path: Path
    run_dir: Path
    results_dir: Path


class RunHistoryError(RuntimeError):
    """Raised when run history cannot be scanned without unsafe filesystem access."""


def find_same_context_runs(
    state_dir: Path,
    workflow_identity: str,
    workflow_name: str,
    workflow_signature: str,
) -> tuple[RunHistoryRecord, ...]:
    records: list[RunHistoryRecord] = []
    stages_root = state_dir / EXECUTION_STAGES_DIR_NAME
    results_root = state_dir / EXECUTION_RESULTS_DIR_NAME
    if not _history_root_exists(stages_root):
        return ()
    for run_dir in _candidate_run_dirs(stages_root):
        safe_manifest = _safe_candidate_manifest(stages_root, run_dir)
        if safe_manifest is None:
            continue
        manifest_path = safe_manifest
        manifest = _read_run_manifest(manifest_path)
        if manifest is None:
            continue
        if not _matches_context(
            manifest,
            workflow_identity,
            workflow_name,
            workflow_signature,
        ):
            continue
        record = _history_record_for_manifest(
            manifest,
            manifest_path,
            run_dir,
            stages_root,
            results_root,
        )
        if record is not None:
            records.append(record)
    return tuple(sorted(records, key=_started_at, reverse=True))


def exact_run(state_dir: Path, artifact_key: str) -> RunHistoryRecord:
    """Resolve one recorded artifact key independently of current workflow inputs."""
    key = validate_run_key_name(artifact_key)
    stages = state_dir / EXECUTION_STAGES_DIR_NAME
    run_dir = _contained_run_path(stages, key)
    path = _safe_candidate_manifest(stages, run_dir)
    manifest = _read_run_manifest(path) if path is not None else None
    if (
        manifest is None
        or path is None
        or manifest.status not in {"succeeded", "failed"}
    ):
        raise ValueError("No completed run with this exact artifact key.")
    record = _history_record_for_manifest(
        manifest, path, run_dir, stages, state_dir / EXECUTION_RESULTS_DIR_NAME
    )
    if record is None:
        raise ValueError("Manifest identity differs from the requested run.")
    _ensure_no_symlink_metadata_components(state_dir, record.results_dir)
    return record


def _history_root_exists(stages_root: Path) -> bool:
    try:
        root_stat = stages_root.lstat()
    except FileNotFoundError:
        return False
    except PermissionError:
        raise
    except OSError as exc:
        raise RunHistoryError("Cannot inspect run history safely.") from exc
    if stat.S_ISLNK(root_stat.st_mode):
        raise RunHistoryError("Run history root contains a symlink.")
    return stat.S_ISDIR(root_stat.st_mode)


def _read_run_manifest(path: Path) -> RunManifest | None:
    try:
        payload = json.loads(read_contained_bytes(path.parent, path.name))
    except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    return _validate_run_manifest(payload)


def _validate_run_manifest(payload: object) -> RunManifest | None:
    try:
        return RunManifest.model_validate(payload)
    except ValidationError:
        return None


def _history_record_for_manifest(
    manifest: RunManifest,
    manifest_path: Path,
    run_dir: Path,
    stages_root: Path,
    results_root: Path,
) -> RunHistoryRecord | None:
    try:
        run_key_name = validate_run_key_name(manifest.run_key_name)
    except ValueError:
        return None
    if run_dir.name != run_key_name:
        return None
    _contained_run_path(stages_root, run_key_name)
    results_dir = _contained_run_path(results_root, run_key_name)
    return RunHistoryRecord(
        manifest=manifest,
        manifest_path=manifest_path,
        run_dir=run_dir,
        results_dir=results_dir,
    )


def _candidate_run_dirs(stages_root: Path) -> tuple[Path, ...]:
    try:
        return tuple(stages_root.iterdir())
    except FileNotFoundError:
        return ()
    except NotADirectoryError:
        return ()
    except PermissionError:
        raise
    except OSError as exc:
        raise RunHistoryError("Cannot inspect run history safely.") from exc


def _safe_candidate_manifest(stages_root: Path, run_dir: Path) -> Path | None:
    manifest_path = run_dir / run_manifest_relative_path()
    try:
        manifest_lstat = manifest_path.lstat()
    except FileNotFoundError:
        return None
    except NotADirectoryError:
        return None
    except PermissionError:
        raise
    except OSError as exc:
        raise RunHistoryError("Cannot inspect run history metadata safely.") from exc
    _ensure_contained_run_path(stages_root, run_dir)
    _ensure_no_symlink_metadata_components(stages_root, manifest_path)
    _ensure_contained_run_path(stages_root, manifest_path)
    if not is_single_link_regular_file(manifest_lstat):
        raise RunHistoryError("Run history metadata path is not a safe file.")
    return manifest_path


def _contained_run_path(root: Path, run_key_name: str) -> Path:
    candidate = root / run_key_name
    _ensure_contained_run_path(root, candidate)
    return candidate


def _ensure_contained_run_path(root: Path, candidate: Path) -> None:
    try:
        contained = resolved_path_is_contained(root, candidate)
    except PermissionError:
        raise
    except OSError as exc:
        raise RunHistoryError("Cannot inspect run history path safely.") from exc
    if not contained:
        raise RunHistoryError("Run history path escapes its expected root.")


def _ensure_no_symlink_metadata_components(root: Path, candidate: Path) -> None:
    if path_has_symlink_component(root):
        raise RunHistoryError("Run history metadata path contains a symlink.")
    try:
        relative = candidate.relative_to(root)
    except ValueError as exc:
        raise RunHistoryError(
            "Run history metadata path escapes its expected root."
        ) from exc
    if relative_path_has_symlink(root, relative):
        raise RunHistoryError("Run history metadata path contains a symlink.")


def _started_at(record: RunHistoryRecord) -> datetime:
    return datetime.fromisoformat(record.manifest.started_at)


def _matches_context(
    manifest: RunManifest,
    workflow_identity: str,
    workflow_name: str,
    workflow_signature: str,
) -> bool:
    return (
        manifest.workflow_identity == workflow_identity
        and manifest.workflow_name == workflow_name
        and manifest.workflow_signature == workflow_signature
    )

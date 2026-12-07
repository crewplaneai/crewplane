from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict, field_validator

from crewplane.architecture.safe_files import (
    is_safe_relative_path,
    is_windows_device_name,
)

MAX_ARTIFACT_PATH_COMPONENT_CHARS = 180
RESULT_EXCERPT_CHARS = 4096
REVIEW_AUDIT_DIRECTORY_PREFIX = "review-audit-round-"
_STAGE_PATTERN = re.compile(r"[^a-z0-9._-]+")
_ARTIFACT_PATTERN = re.compile(r"[^a-z0-9]+")

type QuoteSpans = tuple[tuple[int, int], ...]


class ArtifactContract(BaseModel):
    """Compiled, adapter-neutral locations for one node's artifacts."""

    model_config = ConfigDict(extra="forbid")

    stage_path: str | None = None
    output_path: str
    findings_path: str | None = None
    log_path: str | None = None
    manifest_path: str | None = None
    result_path: str | None = None

    @field_validator(
        "stage_path",
        "output_path",
        "findings_path",
        "log_path",
        "manifest_path",
        "result_path",
    )
    @classmethod
    def _validate_relative_locator(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not is_safe_relative_path(value):
            raise ValueError("Artifact locators must be nonblank safe relative paths.")
        return value


@dataclass(frozen=True)
class NodeArtifactRequest:
    """Node identity paired with its compiled artifact locations."""

    node_id: str
    contract: ArtifactContract

    def __post_init__(self) -> None:
        if not self.node_id.strip():
            raise ValueError("Artifact requests require a nonblank node_id.")
        if self.contract.stage_path is None:
            raise ValueError("Artifact requests require a stage_path locator.")


@dataclass(frozen=True)
class VerifiedNodeArtifact:
    """Artifact bytes verified against the persisted node descriptor."""

    path: Path
    payload: bytes
    size_bytes: int
    sha256: str
    quote_spans: QuoteSpans | None = None

    def __post_init__(self) -> None:
        if self.size_bytes != len(self.payload):
            raise ValueError("Verified artifact size does not match its payload.")
        if hashlib.sha256(self.payload).hexdigest() != self.sha256:
            raise ValueError("Verified artifact hash does not match its payload.")


def artifact_contract_for_node(
    node_id: str,
    findings_enabled: bool,
) -> ArtifactContract:
    stage_path = build_stage_directory_name(node_id)
    output_path = build_result_filename(node_id)
    return ArtifactContract(
        stage_path=stage_path,
        output_path=output_path,
        findings_path=(build_findings_filename(node_id) if findings_enabled else None),
        log_path=f"{stage_path}/logs",
        result_path=output_path,
    )


def build_stage_directory_name(node_id: str) -> str:
    safe_name = safe_stage_name(node_id)
    if len(safe_name) <= MAX_ARTIFACT_PATH_COMPONENT_CHARS:
        return safe_name
    return bounded_artifact_name(safe_name, f"--{artifact_name_hash(node_id)}")


def build_result_filename(node_id: str) -> str:
    return bounded_artifact_filename(node_id, safe_stage_name(node_id), "-result.md")


def build_findings_filename(node_id: str) -> str:
    return bounded_artifact_filename(node_id, safe_stage_name(node_id), "-findings.md")


def build_review_audit_directory_name(audit_round_num: int) -> str:
    return f"{REVIEW_AUDIT_DIRECTORY_PREFIX}{audit_round_num}"


def build_task_round_filename(task_id: str, round_num: int) -> str:
    return f"{task_id}_round{round_num}.md"


def parse_task_round(stem: str) -> tuple[str, int]:
    if "_round" not in stem:
        return stem, 0
    try:
        task_id, round_str = stem.rsplit("_round", 1)
        return task_id, int(round_str)
    except ValueError:
        return stem, 0


def parse_audit_round(dir_name: str) -> int:
    if not dir_name.startswith(REVIEW_AUDIT_DIRECTORY_PREFIX):
        return 0
    try:
        return int(dir_name[len(REVIEW_AUDIT_DIRECTORY_PREFIX) :])
    except ValueError:
        return 0


def safe_artifact_name(name: str) -> str:
    stripped = name.strip().lower()
    if not stripped or stripped in {".", ".."}:
        return "task"
    slug = _ARTIFACT_PATTERN.sub("-", stripped).strip("-")
    return slug or "task"


def bounded_artifact_filename(name: str, safe_prefix: str, suffix: str) -> str:
    if is_windows_device_name(f"{safe_prefix}{suffix}"):
        safe_prefix = f"safe-{safe_prefix}"
    if len(f"{safe_prefix}{suffix}") <= MAX_ARTIFACT_PATH_COMPONENT_CHARS:
        return f"{safe_prefix}{suffix}"
    return bounded_artifact_name(safe_prefix, f"--{artifact_name_hash(name)}{suffix}")


def bounded_artifact_name(safe_prefix: str, suffix: str) -> str:
    if len(suffix) >= MAX_ARTIFACT_PATH_COMPONENT_CHARS:
        raise ValueError("Generated suffix exceeds path component budget.")
    if is_windows_device_name(f"{safe_prefix}{suffix}"):
        safe_prefix = f"safe-{safe_prefix}"
    available = MAX_ARTIFACT_PATH_COMPONENT_CHARS - len(suffix)
    prefix = safe_prefix[:available].rstrip("-._")
    if not prefix:
        prefix = "artifact"[:available]
    return f"{prefix}{suffix}"


def safe_stage_name(name: str) -> str:
    stripped = name.strip().lower()
    if not stripped or stripped in {".", ".."}:
        return "task"
    slug = _STAGE_PATTERN.sub("-", stripped)
    if slug in {".", ".."}:
        return "task"
    return windows_safe_generated_name(slug or "task", name)


def windows_safe_generated_name(slug: str, original: str) -> str:
    if slug.endswith((".", " ")):
        slug = f"{slug.rstrip('. ') or 'task'}--{artifact_name_hash(original)}"
    if is_windows_device_name(slug):
        slug = f"safe-{slug}"
    return slug


def artifact_name_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


def review_metadata_path(output_file: Path) -> Path:
    return output_file.with_suffix(".review.json")


def review_raw_output_path(output_file: Path) -> Path:
    return output_file.with_suffix(".raw.txt")


def candidate_identity_path(output_file: Path) -> Path:
    return output_file.with_suffix(".candidate.json")


def build_reviewer_state_filename(task_id: str, round_num: int) -> str:
    return f"{safe_artifact_name(task_id)}-round-{round_num}.state.json"


def build_log_filename(
    task_id: str,
    audit_round_num: int | None = None,
    round_num: int | None = None,
) -> str:
    audit_part = f"-audit{audit_round_num}" if audit_round_num is not None else ""
    round_part = f"-round{round_num}" if round_num is not None else ""
    suffix = f"{audit_part}{round_part}.log"
    return bounded_artifact_filename(task_id, safe_artifact_name(task_id), suffix)

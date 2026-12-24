"""Bound invocation history to the published files of a compiled node."""

from pathlib import Path

from crewplane.architecture.contracts.artifacts import (
    build_review_audit_directory_name,
    build_task_round_filename,
    parse_audit_round,
    parse_task_round,
    review_raw_output_path,
)
from crewplane.artifacts.atomic import json_bytes
from crewplane.core.execution_state import MemoryOutput, NodeState
from crewplane.core.file_hashing import ContentSignature
from crewplane.core.preflight.compiled_records import (
    PreflightExecutionNode,
    ProviderRecord,
)
from crewplane.core.review_policy import (
    audit_rounds_or_default,
    maximum_review_round,
    remediation_depth_or_default,
)

from .outcomes import STRUCTURED_LIMIT_BYTES, read_review


def output_provider(node: PreflightExecutionNode, item: MemoryOutput) -> ProviderRecord:
    """Reject even safe paths if they name a different invocation."""
    provider = next(
        (p for p in node.provider_records if p.task_id == item.task_id), None
    )
    if provider is None or provider.role != item.role:
        raise ValueError("unknown invocation producer")
    expected = invocation_path(node, provider, item.audit_round_num, item.round_num)
    if expected.as_posix() != item.relative_path:
        raise ValueError("invocation locator attribution mismatch")
    return provider


def invocation_path(
    node: PreflightExecutionNode,
    provider: ProviderRecord,
    audit: int | None,
    number: int,
) -> Path:
    stage = node.artifact_contract.stage_path
    if not stage:
        raise ValueError("missing invocation stage")
    policy = node.execution_policy
    audits = audit_rounds_or_default(policy.audit_rounds)
    directory = Path(stage)
    if audits > 1:
        if audit is None or audit > audits:
            raise ValueError("invalid audit")
        directory /= build_review_audit_directory_name(audit)
    elif audit is not None:
        raise ValueError("unexpected audit")
    reviewing = any(p.role == "reviewer" for p in node.provider_records)
    last = (
        maximum_review_round(remediation_depth_or_default(policy.depth))
        if reviewing
        else policy.single_provider_total_rounds
    )
    if number > last or (
        number == 0
        and (provider.role != "reviewer" or policy.review_starts_with != "reviewer")
    ):
        raise ValueError("invalid invocation round")
    return directory / build_task_round_filename(provider.task_id, number)


def retain_memory_outputs(
    state: NodeState,
    node: PreflightExecutionNode,
    stages_dir: Path,
    selected: tuple[Path, ...],
    publications: dict[Path, ContentSignature],
) -> None:
    """Reserve the entire canonical state before adding optional descriptors."""
    selected_paths = set(selected)
    if (
        selected_paths - publications.keys()
        and (node.execution_policy.audit_rounds or 1) > 1
    ):
        review = read_review(stages_dir, node)
        selected_paths.update(
            entry.producer_file
            for entry in review.selected or ()
            if entry.output_file in selected_paths
            and publications.get(entry.producer_file)
            == (entry.size_bytes, entry.sha256)
        )
    tasks = {p.task_id: p for p in node.provider_records}
    history = []
    originals = {
        review_raw_output_path(path) for path in publications if path.suffix == ".md"
    }
    invocations = publications.keys() - originals
    for path in invocations:
        size, digest = publications[path]
        raw = publications.get(review_raw_output_path(path))
        task_id, number = parse_task_round(path.stem)
        if task_id not in tasks or not path.is_relative_to(stages_dir):
            continue
        relative = path.relative_to(stages_dir)
        audit = (
            parse_audit_round(path.parent.name) if len(relative.parts) == 3 else None
        )
        try:
            item = MemoryOutput(
                task_id=task_id,
                role=tasks[task_id].role.value,
                audit_round_num=audit,
                round_num=number,
                relative_path=relative.as_posix(),
                size_bytes=size,
                sha256=digest,
                selected=path in selected_paths,
                raw_size_bytes=raw[0] if raw else None,
                raw_sha256=raw[1] if raw else None,
            )
            output_provider(node, item)
        except ValueError:
            continue
        history.append(item)
    history.sort(
        key=lambda x: (
            not x.selected,
            x.role != "reviewer" if x.selected else False,
            x.audit_round_num or 0,
            x.round_num,
            x.task_id,
        )
    )
    state.memory_outputs = history
    state.omitted_memory_outputs = len(invocations) - len(history) or None
    bound_memory_outputs(state)


def bound_memory_outputs(state: NodeState) -> None:
    """Fit priority-ordered history around the current canonical node metadata."""
    if state.memory_outputs is None and state.omitted_memory_outputs is None:
        return
    history = state.memory_outputs or []
    total = len(history) + (state.omitted_memory_outputs or 0)
    # Even the omission count may no longer fit after branch export.
    state.memory_outputs = None
    state.omitted_memory_outputs = None
    # Find the largest prefix that fits the exact indented, escaped disk format.
    low, high = 0, len(history)
    while low <= high:
        count = (low + high) // 2
        candidate = state.model_copy(
            update={
                "memory_outputs": history[:count] if count or not total else None,
                "omitted_memory_outputs": total - count or None,
            }
        )
        if (
            len(json_bytes(candidate.model_dump(mode="json", exclude_none=True)))
            <= STRUCTURED_LIMIT_BYTES
        ):
            state.memory_outputs = candidate.memory_outputs
            state.omitted_memory_outputs = candidate.omitted_memory_outputs
            low = count + 1
        else:
            high = count - 1

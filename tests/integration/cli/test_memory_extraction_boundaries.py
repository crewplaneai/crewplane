from __future__ import annotations

import asyncio
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from crewplane.artifacts.locks import SameContextLock
from crewplane.artifacts.memory.receipts import (
    extraction_attempt,
    read_extraction,
)
from crewplane.cli.memory import extraction
from crewplane.cli.run.observability import WorkflowCancelledByUser
from crewplane.runtime.agent.process.drain import (
    ProcessDrainError,
    ProcessDrainEvidence,
)
from tests.helpers.memory_runtime import (
    extraction_timeout_on_invocation,
    setup_parent,
    write_extraction,
)
from tests.helpers.platforms import requires_project_memory

pytestmark = requires_project_memory


async def run_extractor(config, parent):
    from crewplane.artifacts.memory.evidence import capture_evidence

    packet = capture_evidence(parent.plan, parent.stages_dir, parent.results_dir)
    async with extraction_attempt(parent.stages_dir) as attempt:
        return await extraction.execute_extraction(
            config, parent, packet, attempt, "alpha", Mock(return_value=()), ""
        )


@pytest.mark.parametrize("failure", ["provider", "timeout", "task", "user", "process"])
@pytest.mark.parametrize("cleanup_confirmed", [False, True])
@pytest.mark.parametrize("receipt_failure", [False, True])
def test_exceptional_extraction_preserves_failure_precedence(
    tmp_path: Path, monkeypatch, failure, cleanup_confirmed, receipt_failure
):
    config, parent, _packet, _fixtures, _console = setup_parent(tmp_path)
    errors = {
        "provider": RuntimeError("provider failed"),
        "timeout": TimeoutError("deadline expired"),
        "task": asyncio.CancelledError("task cancelled"),
        "user": WorkflowCancelledByUser(),
        "process": ProcessDrainError(
            ProcessDrainEvidence(123, 123, True, False), "not drained"
        ),
    }
    error = errors[failure]
    storage_error = OSError("receipt unavailable")
    original = extraction.save_extraction

    async def fail(*_args, **kwargs):
        del _args
        kwargs["artifact_locations"].cleanup_confirmed = cleanup_confirmed
        raise error

    def save(attempt, receipt):
        if receipt_failure and receipt.provider_status != "not_started":
            raise storage_error
        original(attempt, receipt)

    monkeypatch.setattr(extraction, "execute_workflow_run", fail)
    monkeypatch.setattr(extraction, "save_extraction", save)
    manifest = (parent.stages_dir / "manifests/run.json").read_bytes()
    if not cleanup_confirmed:
        with pytest.raises(extraction.ExtractionCleanupError) as captured:
            asyncio.run(run_extractor(config, parent))
        assert captured.value.__cause__ is error
    elif failure in {"task", "user", "process"}:
        with pytest.raises(type(error)) as captured:
            asyncio.run(run_extractor(config, parent))
        assert captured.value is error
    elif receipt_failure:
        with pytest.raises(OSError) as captured:
            asyncio.run(run_extractor(config, parent))
        assert captured.value is storage_error
    else:
        result = asyncio.run(run_extractor(config, parent))
        status = "timeout" if failure == "timeout" else "failed"
        assert result.reason == (
            "extractor_timeout" if status == "timeout" else "provider_failure"
        )
        assert result.proposals is None
    receipt = read_extraction(parent.stages_dir)
    assert receipt.provider_status == (
        "not_started"
        if receipt_failure
        else "timeout"
        if failure == "timeout"
        else "failed"
    )
    if not receipt_failure:
        assert receipt.cleanup_confirmed is (cleanup_confirmed and failure != "process")
        assert receipt.lock_released is True
    assert (parent.stages_dir / "manifests/run.json").read_bytes() == manifest


@pytest.mark.parametrize("cancel", ["task", "user"])
def test_extraction_cancellation_propagates_even_if_receipt_publication_fails(
    tmp_path: Path, monkeypatch, cancel
):
    config, parent, packet, _fixtures, _console = setup_parent(tmp_path)
    error = asyncio.CancelledError() if cancel == "task" else WorkflowCancelledByUser()
    monkeypatch.setattr(
        extraction, "execute_workflow_run", AsyncMock(side_effect=error)
    )
    original = extraction.save_extraction
    calls = 0

    def fail_terminal_receipt(stages, receipt):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise OSError("receipt storage unavailable")
        original(stages, receipt)

    monkeypatch.setattr(extraction, "save_extraction", fail_terminal_receipt)
    with pytest.raises(type(error)):
        asyncio.run(run_extractor(config, parent))


@pytest.mark.parametrize("receipt_failure", [False, True])
def test_unconfirmed_extraction_lock_release_remains_fatal(
    tmp_path: Path, monkeypatch, receipt_failure
):
    config, parent, packet, _fixtures, _console = setup_parent(tmp_path)
    child = replace(parent, lock_released=False)
    monkeypatch.setattr(
        extraction, "execute_workflow_run", AsyncMock(return_value=child)
    )
    original = extraction.save_extraction
    calls = 0

    def save(stages, receipt):
        nonlocal calls
        calls += 1
        if receipt_failure and calls > 1:
            raise OSError("receipt storage unavailable")
        original(stages, receipt)

    monkeypatch.setattr(extraction, "save_extraction", save)
    with pytest.raises(extraction.ExtractionCleanupError):
        asyncio.run(run_extractor(config, parent))


@pytest.mark.parametrize("validation_status", ["succeeded", "failed"])
def test_validation_receipt_write_error_propagates(
    tmp_path: Path, monkeypatch, validation_status
):
    config, parent, packet, fixtures, _console = setup_parent(tmp_path)
    if validation_status == "succeeded":
        write_extraction(fixtures, packet)
    else:
        (fixtures / "extract.md").write_bytes(b"Not a candidate document.")
    original = extraction.save_extraction
    storage_error = OSError("validation receipt unavailable")

    def save(attempt, receipt):
        if receipt.validation_status == validation_status:
            raise storage_error
        original(attempt, receipt)

    monkeypatch.setattr(extraction, "save_extraction", save)
    with pytest.raises(OSError) as captured:
        asyncio.run(run_extractor(config, parent))
    assert captured.value is storage_error
    receipt = read_extraction(parent.stages_dir)
    assert receipt.provider_status == "succeeded"
    assert receipt.completion_eligible
    assert receipt.validation_status == "not_attempted"


def test_unconfirmed_process_cleanup_is_not_an_ordinary_learning_failure(
    tmp_path: Path, monkeypatch
):
    config, parent, packet, _fixtures, _console = setup_parent(tmp_path)
    error = ProcessDrainError(
        ProcessDrainEvidence(123, 123, True, False), "not drained"
    )
    monkeypatch.setattr(
        extraction, "execute_workflow_run", AsyncMock(side_effect=error)
    )
    with pytest.raises(ProcessDrainError, match="not drained"):
        asyncio.run(run_extractor(config, parent))


@pytest.mark.parametrize("timeout", [False, True])
@pytest.mark.parametrize("release_raises", [False, True])
def test_exceptional_child_completion_preserves_unconfirmed_own_release(
    tmp_path: Path, monkeypatch, timeout, release_raises
):
    config, parent, _packet, _fixtures, _console = setup_parent(tmp_path)
    original = SameContextLock.release
    handles = []

    def refused(lock, terminal_complete=True, cleanup_unconfirmed=False):
        assert terminal_complete and not cleanup_unconfirmed
        handles.append(lock)
        if release_raises:
            raise OSError("cannot inspect lock owner")
        return False

    monkeypatch.setattr(SameContextLock, "release", refused)
    timeout_context = (
        extraction_timeout_on_invocation(
            monkeypatch, config.settings.memory.extraction_timeout_seconds
        )
        if timeout
        else nullcontext()
    )
    try:
        with (
            timeout_context,
            pytest.raises(extraction.ExtractionCleanupError, match="release"),
        ):
            asyncio.run(run_extractor(config, parent))
        assert len(handles) == 1
        assert handles[0].lock_dir.is_dir()
    finally:
        for handle in handles:
            assert original(handle)

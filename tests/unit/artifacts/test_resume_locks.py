from __future__ import annotations

import json
import shutil
from unittest.mock import mock_open, patch

import pytest

import crewplane.artifacts.locks.process_identity as process_identity
from crewplane.artifacts.locks import (
    LOCK_OWNER_FILENAME,
    ResumeLockError,
    acquire_same_context_lock,
    posix_policy,
)
from crewplane.artifacts.locks.process_identity import (
    ProcessIdentity,
    ProcessInspector,
)
from crewplane.artifacts.naming import build_lock_name
from tests.helpers.platforms import requires_lock_recovery
from tests.helpers.resume import (
    WORKFLOW_IDENTITY,
    WORKFLOW_NAME,
    WORKFLOW_SIGNATURE,
)
from tests.helpers.resume_locks import FakeProcessInspector, UnsafeProcessInspector


@requires_lock_recovery
def test_process_inspector_treats_pid_start_identity_mismatch_as_not_live(
    monkeypatch,
) -> None:
    def kill(pid: int, signal_number: int) -> None:
        assert pid == 100
        assert signal_number == 0

    def process_start(pid: int) -> str:
        assert pid == 100
        return "new-start"

    monkeypatch.setattr(process_identity.os, "kill", kill)
    monkeypatch.setattr(process_identity, "process_start_identity", process_start)
    monkeypatch.setattr(process_identity.socket, "gethostname", lambda: "host")

    assert not ProcessInspector().is_live(
        ProcessIdentity(
            pid=100,
            hostname="host",
            start_identity="old-start",
        )
    )


@requires_lock_recovery
def test_process_inspector_rejects_out_of_range_process_id(monkeypatch) -> None:
    def kill(pid: int, signal_number: int) -> None:
        assert pid == 2_147_483_648
        assert signal_number == 0
        raise OverflowError("signed integer is greater than maximum")

    monkeypatch.setattr(process_identity.os, "kill", kill)
    monkeypatch.setattr(process_identity.socket, "gethostname", lambda: "host")

    with pytest.raises(RuntimeError, match="out-of-range process ID"):
        ProcessInspector().is_live(
            ProcessIdentity(
                pid=2_147_483_648,
                hostname="host",
                start_identity="provider-start",
            )
        )


@requires_lock_recovery
def test_process_start_identity_handles_spaces_and_parentheses_in_command() -> None:
    fields_after_command = ["S", *(str(index) for index in range(4, 23))]
    stat_content = f"100 (provider (worker) cli) {' '.join(fields_after_command)}"

    with (
        patch.object(process_identity, "platform", "linux"),
        patch("builtins.open", mock_open(read_data=stat_content)),
    ):
        identity = process_identity.process_start_identity(100)

    assert identity == "22"


@requires_lock_recovery
def test_process_inspector_detects_live_process_group(monkeypatch) -> None:
    def killpg(process_group_id: int, signal_number: int) -> None:
        assert process_group_id == 100
        assert signal_number == 0

    monkeypatch.setattr(process_identity.os, "killpg", killpg)

    assert ProcessInspector().is_process_group_live(100)


@requires_lock_recovery
def test_process_inspector_rejects_out_of_range_process_group(monkeypatch) -> None:
    def killpg(process_group_id: int, signal_number: int) -> None:
        assert process_group_id == 2_147_483_648
        assert signal_number == 0
        raise OverflowError("signed integer is greater than maximum")

    monkeypatch.setattr(process_identity.os, "killpg", killpg)

    with pytest.raises(RuntimeError, match="out-of-range process group"):
        ProcessInspector().is_process_group_live(2_147_483_648)


def test_acquire_update_and_release_same_context_lock(tmp_path) -> None:
    lock = acquire_same_context_lock(
        tmp_path,
        WORKFLOW_NAME,
        WORKFLOW_IDENTITY,
        WORKFLOW_SIGNATURE,
        process_inspector=FakeProcessInspector(100, "start"),
    )

    lock.update_run("run", "workflow--run")
    owner = json.loads(
        (lock.lock_dir / LOCK_OWNER_FILENAME).read_text(encoding="utf-8")
    )
    assert owner["run_id"] == "run"
    assert owner["workflow_identity"] == WORKFLOW_IDENTITY
    assert WORKFLOW_IDENTITY not in lock.lock_dir.name


def test_same_context_lock_records_monotonic_terminal_recovery(
    tmp_path,
) -> None:
    lock = acquire_same_context_lock(
        tmp_path,
        WORKFLOW_NAME,
        WORKFLOW_IDENTITY,
        WORKFLOW_SIGNATURE,
        process_inspector=FakeProcessInspector(100, "start"),
    )
    lock.update_run("run", "workflow--run")

    lock.record_terminal_recovery(
        "outcome_selected",
        "failed",
        "branch export failed",
    )
    lock.record_terminal_recovery(
        "terminal_views_published",
        "failed",
        "branch export failed",
    )
    lock.record_terminal_recovery(
        "observer_shutdown_complete",
        "failed",
        "branch export failed",
    )

    owner = json.loads(
        (lock.lock_dir / LOCK_OWNER_FILENAME).read_text(encoding="utf-8")
    )
    assert owner["terminal_recovery"] == {
        "phase": "observer_shutdown_complete",
        "status": "failed",
        "reason": "branch export failed",
    }

    lock.release()

    assert not lock.lock_dir.exists()


def test_same_context_lock_rejects_skipped_terminal_recovery_phase(tmp_path) -> None:
    lock = acquire_same_context_lock(
        tmp_path,
        WORKFLOW_NAME,
        WORKFLOW_IDENTITY,
        WORKFLOW_SIGNATURE,
        process_inspector=FakeProcessInspector(100, "start"),
    )
    lock.update_run("run", "workflow--run")

    with pytest.raises(ResumeLockError, match="must begin with outcome_selected"):
        lock.record_terminal_recovery(
            "terminal_views_published",
            "succeeded",
            None,
        )

    lock.record_terminal_recovery("outcome_selected", "succeeded", None)
    with pytest.raises(ResumeLockError, match="cannot skip or regress"):
        lock.record_terminal_recovery(
            "observer_shutdown_complete",
            "succeeded",
            None,
        )

    lock.release()


def test_acquire_update_and_release_lock_without_process_start_identity(
    tmp_path,
) -> None:
    lock = acquire_same_context_lock(
        tmp_path,
        WORKFLOW_NAME,
        WORKFLOW_IDENTITY,
        WORKFLOW_SIGNATURE,
        process_inspector=FakeProcessInspector(100, None),
    )

    lock.update_run("run", "workflow--run")
    owner = json.loads(
        (lock.lock_dir / LOCK_OWNER_FILENAME).read_text(encoding="utf-8")
    )
    assert owner["run_id"] == "run"

    lock.release()

    assert not lock.lock_dir.exists()


@requires_lock_recovery
def test_live_owner_fails_closed(tmp_path) -> None:
    lock = acquire_same_context_lock(
        tmp_path,
        WORKFLOW_NAME,
        WORKFLOW_IDENTITY,
        WORKFLOW_SIGNATURE,
        process_inspector=FakeProcessInspector(100, "start"),
    )
    try:
        with pytest.raises(ResumeLockError, match="live same-context"):
            acquire_same_context_lock(
                tmp_path,
                WORKFLOW_NAME,
                WORKFLOW_IDENTITY,
                WORKFLOW_SIGNATURE,
                process_inspector=FakeProcessInspector(200, "new", live=True),
            )
    finally:
        lock.release()


@requires_lock_recovery
def test_empty_lock_directory_recovers_after_grace(tmp_path) -> None:
    lock_name = build_lock_name(WORKFLOW_NAME, WORKFLOW_IDENTITY, WORKFLOW_SIGNATURE)
    (tmp_path / "locks" / lock_name).mkdir(parents=True)

    lock = acquire_same_context_lock(
        tmp_path,
        WORKFLOW_NAME,
        WORKFLOW_IDENTITY,
        WORKFLOW_SIGNATURE,
        grace_seconds=0,
        process_inspector=FakeProcessInspector(200, "new"),
    )
    try:
        assert (lock.lock_dir / LOCK_OWNER_FILENAME).exists()
    finally:
        lock.release()


@requires_lock_recovery
def test_ownerless_grace_restarts_for_recreated_lock(tmp_path, monkeypatch) -> None:
    lock_name = build_lock_name(WORKFLOW_NAME, WORKFLOW_IDENTITY, WORKFLOW_SIGNATURE)
    lock_dir = tmp_path / "locks" / lock_name
    lock_dir.mkdir(parents=True)
    times = iter([0.0, 0.2, 1.5])
    sleep_calls: list[float] = []

    def fake_monotonic() -> float:
        return next(times, 1.6)

    def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)
        if len(sleep_calls) == 1:
            shutil.rmtree(lock_dir)
            lock_dir.mkdir(parents=True)
            return
        owner = {
            "owner_token": "other-owner",
            "pid": 100,
            "hostname": "host",
            "process_start_identity": "other-start",
            "acquired_at": "2026-06-09T12:00:00",
            "workflow_identity": WORKFLOW_IDENTITY,
            "workflow_signature": WORKFLOW_SIGNATURE,
        }
        (lock_dir / LOCK_OWNER_FILENAME).write_text(
            json.dumps(owner),
            encoding="utf-8",
        )

    monkeypatch.setattr(posix_policy, "monotonic", fake_monotonic)
    monkeypatch.setattr(posix_policy, "sleep", fake_sleep)

    with pytest.raises(ResumeLockError, match="live same-context"):
        acquire_same_context_lock(
            tmp_path,
            WORKFLOW_NAME,
            WORKFLOW_IDENTITY,
            WORKFLOW_SIGNATURE,
            grace_seconds=1.0,
            process_inspector=FakeProcessInspector(200, "new", live=True),
        )

    assert len(sleep_calls) == 2


@requires_lock_recovery
def test_malformed_owner_lock_fails_closed_and_preserves_lock(tmp_path) -> None:
    lock_name = build_lock_name(WORKFLOW_NAME, WORKFLOW_IDENTITY, WORKFLOW_SIGNATURE)
    lock_dir = tmp_path / "locks" / lock_name
    lock_dir.mkdir(parents=True)
    (lock_dir / LOCK_OWNER_FILENAME).write_text("{not json", encoding="utf-8")

    with pytest.raises(ResumeLockError, match="unexpected files"):
        acquire_same_context_lock(
            tmp_path,
            WORKFLOW_NAME,
            WORKFLOW_IDENTITY,
            WORKFLOW_SIGNATURE,
            grace_seconds=0,
            process_inspector=FakeProcessInspector(200, "new"),
        )

    assert lock_dir.exists()


@requires_lock_recovery
def test_unsupported_live_check_fails_closed(tmp_path) -> None:
    lock = acquire_same_context_lock(
        tmp_path,
        WORKFLOW_NAME,
        WORKFLOW_IDENTITY,
        WORKFLOW_SIGNATURE,
        process_inspector=FakeProcessInspector(100, "old"),
    )
    try:
        with pytest.raises(ResumeLockError, match="unsupported process check"):
            acquire_same_context_lock(
                tmp_path,
                WORKFLOW_NAME,
                WORKFLOW_IDENTITY,
                WORKFLOW_SIGNATURE,
                process_inspector=UnsafeProcessInspector(200, "new"),
            )
    finally:
        lock.release()

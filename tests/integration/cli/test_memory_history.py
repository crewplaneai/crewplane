import asyncio
from io import StringIO
from threading import Event

import pytest
from rich.console import Console

from crewplane.artifacts.memory.reports import (
    read_outcome,
)
from crewplane.artifacts.run_history import exact_run
from crewplane.cli.memory import history, learning, learning_report
from crewplane.cli.memory.history import historical_report
from crewplane.cli.memory.learning_report import render_learning
from tests.helpers.memory_runtime import (
    protected_read_comparison,
    setup_parent,
    write_extraction,
)
from tests.helpers.platforms import requires_project_memory

pytestmark = requires_project_memory


@pytest.mark.race
def test_reader_with_no_receipt_does_not_claim_the_attempt(tmp_path, monkeypatch):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    record = exact_run(parent.state_dir, parent.plan.run_key_name)
    reading, release = Event(), Event()

    def pause_at_missing_receipt(results):
        assert read_outcome(results) is None
        reading.set()
        assert release.wait(10)
        return None

    monkeypatch.setattr(history, "read_outcome", pause_at_missing_receipt)
    report_console = Console(file=StringIO())

    async def interleave():
        reader = asyncio.create_task(
            asyncio.to_thread(
                asyncio.run, historical_report(tmp_path, record, report_console)
            )
        )
        try:
            assert await asyncio.to_thread(reading.wait, 10)
            return await learning.learn_from_run(config, parent, console)
        finally:
            release.set()
            await reader

    outcome = asyncio.run(interleave())
    assert outcome.report_status == "finalized"
    assert outcome.proposals[0].disposition == "saved"


@pytest.mark.race
def test_historical_report_leaves_summary_with_learner_during_finalization(
    tmp_path, monkeypatch
):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    record = exact_run(parent.state_dir, parent.plan.run_key_name)
    ready, release = Event(), Event()
    persist_receipt = learning_report.persist_receipt

    def pause_after_first_final_receipt(results, outcome):
        saved = persist_receipt(results, outcome)
        if saved and outcome.delivery_revision == 1:
            ready.set()
            assert release.wait(10)
        return saved

    monkeypatch.setattr(
        learning_report, "persist_receipt", pause_after_first_final_receipt
    )
    report_console = Console(file=StringIO())

    async def interleave():
        learner = asyncio.create_task(
            asyncio.to_thread(
                asyncio.run, learning.learn_from_run(config, parent, console)
            )
        )
        try:
            assert await asyncio.to_thread(ready.wait, 10)
            assert read_outcome(parent.results_dir).delivery_revision == 1
            prepared = parent.summary_path.read_bytes()
            await historical_report(tmp_path, record, report_console)
            assert parent.summary_path.read_bytes() == prepared
            assert "1 added" in report_console.file.getvalue()
            assert "Saving is pending" not in report_console.file.getvalue()
        finally:
            release.set()
            await learner
        return learner.result()

    outcome = asyncio.run(interleave())

    assert outcome.report_status == "finalized"
    assert outcome.proposals[0].disposition == "saved"
    assert parent.summary_path.read_text().endswith(
        render_learning(outcome, for_summary=True)
    )


@pytest.mark.race
def test_history_prefers_revised_prepared_receipt_over_initial_summary(
    tmp_path, monkeypatch
):
    from crewplane.artifacts.memory.reports import (
        bind_attempt,
        bind_summary_path,
        summary_locator,
    )
    from crewplane.artifacts.memory.snapshot import capture_snapshot
    from crewplane.core.memory.learning import LearningIdentity
    from crewplane.core.memory.lesson_comparison import SectionRevision
    from crewplane.core.memory.sections import section_markdown
    from tests.helpers.memory import learning_outcome

    _, parent, _, _, console = setup_parent(tmp_path)
    stages, results = parent.stages_dir, parent.results_dir
    record = exact_run(parent.state_dir, parent.plan.run_key_name)
    identity = LearningIdentity(
        run_id=parent.plan.run_id,
        artifact_key=parent.plan.run_key_name,
        workflow_signature=parent.plan.workflow_signature,
        attempt_id="f" * 32,
    )
    bind_attempt(stages, identity)
    bind_summary_path(stages, summary_locator(stages, parent.summary_path))
    original = learning_outcome(capture_snapshot(tmp_path), results).model_copy(
        update={"identity": identity, "summary_path": str(parent.summary_path)}
    )
    previous = learning_report.prepare_delivery(stages, results, original, console)
    (section,) = section_markdown("MEMORY.md", b"- Use the original reads procedure.\n")
    (proposal,) = previous.proposals
    revised = previous.model_copy(
        update={
            "preparation_revision": 1,
            "proposals": (
                proposal.model_copy(
                    update={
                        "operation": "update",
                        "target": SectionRevision.capture(section),
                    }
                ),
            ),
        }
    )
    persist_summary = learning_report.persist_summary
    shown = []

    def inspect_before_revised_summary(stages, outcome):
        assert read_outcome(results).summary_delivery == "pending"
        assert "Action: add this complete lesson" in parent.summary_path.read_text()
        report = Console(file=StringIO())
        asyncio.run(historical_report(tmp_path, record, report))
        shown.append(report.file.getvalue())
        return persist_summary(stages, outcome)

    monkeypatch.setattr(
        learning_report, "persist_summary", inspect_before_revised_summary
    )
    assert (
        learning_report.prepare_delivery(
            stages, results, revised, console
        ).summary_delivery
        == "prepared"
    )

    (historical,) = shown
    assert "Action: replace" in historical
    assert "MEMORY.md (line 1)" in historical
    assert "Action: add this complete lesson" not in historical


@pytest.mark.race
def test_concurrent_historical_readers_display_the_finalized_outcome(
    tmp_path, monkeypatch
):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    outcome = asyncio.run(learning.learn_from_run(config, parent, console))
    record = exact_run(parent.state_dir, parent.plan.run_key_name)
    receipt = (parent.results_dir / "memory-learning.json").read_bytes()
    summary = parent.summary_path.read_bytes()
    first_console = Console(file=StringIO())
    second_console = Console(file=StringIO())
    reading, release = Event(), Event()
    rendered = render_learning(outcome)
    emit = history.emit

    def pause_first_reader(target, message):
        if target is first_console and message == rendered:
            reading.set()
            assert release.wait(10)
        return emit(target, message)

    monkeypatch.setattr(history, "emit", pause_first_reader)

    async def interleave():
        reader = asyncio.create_task(
            asyncio.to_thread(
                asyncio.run, historical_report(tmp_path, record, first_console)
            )
        )
        try:
            assert await asyncio.to_thread(reading.wait, 10)
            await historical_report(tmp_path, record, second_console)
        finally:
            release.set()
            await reader

    asyncio.run(interleave())

    for reader_console in (first_console, second_console):
        output = reader_console.file.getvalue()
        assert "No new learning was run." in output
        assert "Keep protected project reads." in output
        assert "Saving is pending" not in output
    assert (parent.results_dir / "memory-learning.json").read_bytes() == receipt
    assert parent.summary_path.read_bytes() == summary


@pytest.mark.parametrize(
    "state",
    [
        "finalized",
        "pending",
        "unsaved",
        "summary_only",
        "receipt_only",
        "permissions_lost",
    ],
)
def test_history_displays_original_state_without_any_write(
    tmp_path, monkeypatch, state
):
    from unittest.mock import Mock

    from crewplane.artifacts.memory import reports, writer
    from tests.integration.cli.repeat_force_run_support import filesystem_snapshot

    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    body = (
        "Keep protected project reads. See [the guide](../../GUIDE.md).\n\n"
        "```text\nLearning failed. Show &lt;model&gt; literally.\n```"
    )
    write_extraction(
        fixtures,
        packet,
        body=body,
        comparison=protected_read_comparison(tmp_path, state == "unsaved"),
    )
    if state == "pending":
        with monkeypatch.context() as patch:
            patch.setattr(
                learning, "finalize_delivery", Mock(side_effect=InterruptedError)
            )
            with pytest.raises(InterruptedError):
                asyncio.run(learning.learn_from_run(config, parent, console))
    else:
        asyncio.run(learning.learn_from_run(config, parent, console))
    if state == "summary_only":
        (parent.results_dir / "memory-learning.json").unlink()
    elif state == "receipt_only":
        parent.summary_path.unlink()
    elif state == "permissions_lost":
        (tmp_path / ".crewplane/memory-state/permissions.json").unlink()
    record = exact_run(parent.state_dir, parent.plan.run_key_name)
    before = filesystem_snapshot(tmp_path)
    for module, name in [
        (learning, "execute_extraction"),
        (learning, "learn_from_run"),
        (reports, "save_outcome"),
        (reports, "merge_summary"),
        (writer, "writer_lock"),
    ]:
        monkeypatch.setattr(
            module, name, Mock(side_effect=AssertionError("historical mutation"))
        )
    output = Console(file=StringIO(), width=240)
    asyncio.run(historical_report(tmp_path, record, output))
    text = output.file.getvalue()
    assert "No new learning was run." in text
    assert "current memory files were not checked" in text
    assert "Keep protected project reads." in text
    assert "Learning failed. Show &lt;model&gt; literally." in text
    if state in {"pending", "unsaved"}:
        assert all(line in text for line in body.splitlines() if line)
    else:
        assert f"](<{(tmp_path / 'GUIDE.md').as_posix()}>)" in text
    if state == "pending":
        assert "Saving is pending" in text
        assert "### Added" not in text
        assert read_outcome(parent.results_dir).proposals[0].disposition == "pending"
    elif state == "unsaved":
        assert "Not saved" in text
    else:
        assert "1 added" in text
        assert "### Added" not in text
    assert filesystem_snapshot(tmp_path) == before


@pytest.mark.parametrize(
    "damage",
    [
        "missing",
        "invalid_utf8",
        "oversized",
        "incomplete",
        "malformed_locator",
        "missing_custom_locator",
    ],
)
def test_history_falls_back_to_receipt_without_repair(tmp_path, damage):
    from dataclasses import replace

    from crewplane.artifacts.memory.reports import REPORT_LIMIT
    from tests.integration.cli.repeat_force_run_support import filesystem_snapshot

    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    if damage == "missing_custom_locator":
        custom = parent.summary_path.with_name("custom-summary.md")
        parent.summary_path.rename(custom)
        parent = replace(parent, summary_path=custom)
    outcome = asyncio.run(learning.learn_from_run(config, parent, console))
    if damage == "missing_custom_locator":
        (parent.stages_dir / "manifests/memory/summary-path.json").unlink()
        parent.summary_path.unlink()
    elif damage == "missing":
        parent.summary_path.unlink()
    elif damage == "invalid_utf8":
        parent.summary_path.write_bytes(b"\xff")
    elif damage == "oversized":
        with parent.summary_path.open("wb") as stream:
            stream.truncate(REPORT_LIMIT + 1)
    elif damage == "malformed_locator":
        (parent.stages_dir / "manifests/memory/summary-path.json").write_bytes(b"{")
    else:
        parent.summary_path.write_text(
            parent.summary_path.read_text().replace(
                "<!-- /crewplane:learning:v1 -->", ""
            )
        )
    record = exact_run(parent.state_dir, parent.plan.run_key_name)
    before = filesystem_snapshot(tmp_path)
    output = Console(file=StringIO(), width=240)
    asyncio.run(historical_report(tmp_path, record, output))
    assert "- Keep protected project reads." in output.file.getvalue()
    assert read_outcome(parent.results_dir) == outcome
    assert filesystem_snapshot(tmp_path) == before


@pytest.mark.parametrize(
    "damage", ["receipt_identity", "summary_attempt", "receipt_path", "summary_path"]
)
def test_history_rejects_mismatched_identity_and_locators(tmp_path, damage):
    import json

    from tests.integration.cli.repeat_force_run_support import filesystem_snapshot

    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    outcome = asyncio.run(learning.learn_from_run(config, parent, console))
    receipt = parent.results_dir / "memory-learning.json"
    if damage == "summary_attempt":
        parent.summary_path.write_text(
            parent.summary_path.read_text().replace(
                outcome.identity.attempt_id, "0" * 32
            )
        )
    else:
        data = json.loads(receipt.read_bytes())
        if damage == "receipt_identity":
            data["identity"]["attempt_id"] = "0" * 32
        else:
            data[damage] = str(tmp_path / "foreign.md")
        receipt.write_text(json.dumps(data))
    before = filesystem_snapshot(tmp_path)
    record = exact_run(parent.state_dir, parent.plan.run_key_name)
    with pytest.raises(ValueError):
        asyncio.run(historical_report(tmp_path, record, console))
    assert filesystem_snapshot(tmp_path) == before


@pytest.mark.parametrize(
    "state", ["finalized", "pending", "summary_only", "summary_without_plan"]
)
def test_relocated_history_keeps_original_paths_and_does_not_reverify(
    tmp_path, monkeypatch, state
):
    from unittest.mock import Mock

    from typer.testing import CliRunner

    from crewplane.artifacts.naming import preflight_plan_relative_path
    from crewplane.cli.app import app
    from tests.integration.cli.repeat_force_run_support import filesystem_snapshot

    project = tmp_path / "original"
    project.mkdir()
    config, parent, packet, fixtures, console = setup_parent(project)
    body = "See [the guide](../../GUIDE.md)."
    write_extraction(fixtures, packet, body=body)
    pending = state == "pending"
    if pending:
        monkeypatch.setattr(
            learning, "finalize_delivery", Mock(side_effect=InterruptedError)
        )
        with pytest.raises(InterruptedError):
            asyncio.run(learning.learn_from_run(config, parent, console))
    else:
        asyncio.run(learning.learn_from_run(config, parent, console))
    if state in {"summary_only", "summary_without_plan"}:
        (parent.results_dir / "memory-learning.json").unlink()
    if state == "summary_without_plan":
        (parent.stages_dir / preflight_plan_relative_path()).unlink()
    moved = project.rename(tmp_path / "moved")
    monkeypatch.chdir(moved)
    before = filesystem_snapshot(moved)
    result = CliRunner().invoke(
        app, ["memory", "report", "--run", parent.plan.run_key_name]
    )
    assert result.exit_code == 0, result.output
    assert "current memory files were not checked" in result.output
    assert str(project / ".crewplane/memory/MEMORY.md") in result.output
    assert ("Saving is pending" in result.output) == pending
    expected_link = body if pending else f"See [the guide](<{project / 'GUIDE.md'}>)."
    if state == "summary_without_plan":
        expected_link = "See [the guide](<../../../../GUIDE.md>)."
    assert expected_link in result.output
    assert filesystem_snapshot(moved) == before
    assert not project.exists()


@pytest.mark.parametrize("state", ["complete", "empty", "wrong_manifest"])
def test_history_without_a_readable_receipt_checks_the_attempt_before_display(
    tmp_path, state
):
    import json

    from crewplane.architecture.contracts.run_summary import LEARNING_END

    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    asyncio.run(learning.learn_from_run(config, parent, console))
    record = exact_run(parent.state_dir, parent.plan.run_key_name)
    (parent.results_dir / "memory-learning.json").write_bytes(b"{")
    prefix, marker, _ = parent.summary_path.read_text().partition(
        "<!-- report format 2 -->\n"
    )
    body = "  Historical headline  \n\n  Details  \n" if state == "complete" else " \n"
    parent.summary_path.write_bytes((prefix + marker + body + LEARNING_END).encode())
    output = Console(file=StringIO())
    if state == "wrong_manifest":
        attempt = parent.stages_dir / "manifests/memory/learning-attempt.json"
        data = json.loads(attempt.read_bytes())
        data["run_id"] = "different-run"
        attempt.write_bytes(json.dumps(data).encode())

    if state == "complete":
        assert asyncio.run(historical_report(tmp_path, record, output)) is None
    else:
        error = "original run manifest" if state == "wrong_manifest" else "incomplete"
        with pytest.raises(ValueError, match=error):
            asyncio.run(historical_report(tmp_path, record, output))

    warning = "The original learning receipt could not be read.\n"
    text = output.file.getvalue()
    assert "current memory files were not checked.\n" + warning in text
    if state == "complete":
        assert text.endswith(
            warning
            + f"Original summary: {parent.summary_path}\n"
            + "Summary is the only surviving learning copy.\n"
            + f"## Project memory\n\n{body}\n"
        )
    else:
        assert text.endswith(warning)


@pytest.mark.parametrize("summary_only", [False, True])
def test_history_reads_files_and_writes_to_the_supplied_console_off_the_event_loop(
    tmp_path, monkeypatch, summary_only
):
    from threading import get_ident

    from crewplane.architecture import safe_file_operations

    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    asyncio.run(learning.learn_from_run(config, parent, console))
    if summary_only:
        (parent.results_dir / "memory-learning.json").unlink()
    record = exact_run(parent.state_dir, parent.plan.run_key_name)
    loop_thread = get_ident()
    operations = safe_file_operations.safe_file_operations
    emit = history.emit

    def worker_file_operations():
        assert get_ident() != loop_thread, "file access blocked the event loop"
        return operations()

    def emit_off_loop(target, message):
        assert target is output
        assert get_ident() != loop_thread
        return emit(target, message)

    monkeypatch.setattr(
        safe_file_operations, "safe_file_operations", worker_file_operations
    )
    monkeypatch.setattr(history, "emit", emit_off_loop)
    output = Console(file=StringIO())
    asyncio.run(historical_report(tmp_path, record, output))
    assert "Keep protected project reads." in output.file.getvalue()


def _pause_receipt_read(monkeypatch):
    reading, release = Event(), Event()

    def pause_read(results):
        reading.set()
        assert release.wait(10)
        return read_outcome(results)

    monkeypatch.setattr(history, "read_outcome", pause_read)
    return reading, release


@pytest.mark.race
def test_history_cancellation_during_receipt_read_keeps_only_the_header(
    tmp_path, monkeypatch
):
    _, parent, _, _, _ = setup_parent(tmp_path)
    record = exact_run(parent.state_dir, parent.plan.run_key_name)
    output = Console(file=StringIO())
    reading, release = _pause_receipt_read(monkeypatch)

    async def cancel_reader():
        reader = asyncio.create_task(historical_report(tmp_path, record, output))
        try:
            assert await asyncio.to_thread(reading.wait, 10)
            reader.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(reader, 10)
        finally:
            release.set()

    asyncio.run(cancel_reader())
    assert output.file.getvalue().endswith("current memory files were not checked.\n")


@pytest.mark.race
@pytest.mark.parametrize("cancel_waiter", [False, True])
@pytest.mark.parametrize("separate_consoles", [False, True])
def test_history_keeps_shared_stream_reports_together(
    tmp_path, monkeypatch, cancel_waiter, separate_consoles
):
    class UnhashableStream(StringIO):
        __hash__ = None

    _, parent, _, _, _ = setup_parent(tmp_path)
    record = exact_run(parent.state_dir, parent.plan.run_key_name)
    stream = UnhashableStream()
    output = Console(file=stream)
    following = Console(file=stream) if separate_consoles else output
    reading, release = _pause_receipt_read(monkeypatch)

    async def interleave():
        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            group.create_task(historical_report(tmp_path, record, output))
            try:
                assert await asyncio.to_thread(reading.wait, 10)
                if cancel_waiter:
                    waiting = group.create_task(
                        historical_report(tmp_path, record, following)
                    )
                    await asyncio.sleep(0)
                    waiting.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await waiting
                group.create_task(historical_report(tmp_path, record, following))
                await asyncio.sleep(0)
            finally:
                release.set()

    asyncio.run(interleave())
    report = (
        f"Historical learning report for {record.run_dir.name}. No new learning was run.\n"
        "Recorded locations belong to the original run; current memory files were not checked.\n"
        "No learning report is retained for this run.\n"
    )
    assert stream.getvalue() == report * 2


@pytest.mark.race
def test_history_waits_for_blocked_flush_before_releasing_console(tmp_path):
    from threading import get_ident

    _, parent, _, _, _ = setup_parent(tmp_path)
    record = exact_run(parent.state_dir, parent.plan.run_key_name)
    loop_thread = get_ident()
    flushing, release = Event(), Event()

    class SlowStream(StringIO):
        def flush(self):
            flushing.set()
            assert get_ident() != loop_thread, "flush blocked the event loop"
            assert release.wait(10)
            super().flush()

    output = Console(file=SlowStream())

    async def cancel_during_flush():
        reader = asyncio.create_task(historical_report(tmp_path, record, output))
        try:
            assert await asyncio.to_thread(flushing.wait, 10)
            reader.cancel()
            await asyncio.sleep(0)
            assert not reader.done()
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await reader

    asyncio.run(cancel_during_flush())
    assert output.file.getvalue().endswith("No new learning was run.\n")
    assert not output.file.closed

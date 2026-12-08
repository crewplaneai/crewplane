import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from io import StringIO
from threading import Event
from unittest.mock import AsyncMock, Mock

import pytest
from rich.console import Console
from typer.testing import CliRunner

from crewplane.architecture.contracts.run_summary import (
    LEARNING_END,
    LEARNING_START,
    split_learning_summary,
)
from crewplane.artifacts.memory.publication_journal import read_journal
from crewplane.artifacts.memory.receipts import extraction_attempt
from crewplane.artifacts.memory.reports import (
    JOURNAL,
    REPORT_LIMIT,
    merge_summary,
    read_outcome,
)
from crewplane.artifacts.naming import preflight_plan_relative_path
from crewplane.artifacts.run_history import exact_run
from crewplane.cli.app import app
from crewplane.cli.memory import history, learning, learning_report
from crewplane.cli.memory.history import historical_report
from crewplane.cli.memory.learning_report import render_learning
from tests.helpers.memory_runtime import setup_parent, write_extraction
from tests.helpers.platforms import requires_project_memory
from tests.integration.cli.repeat_force_run_support import filesystem_snapshot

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
def test_historical_repair_preserves_newer_learning_section(tmp_path, monkeypatch):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    outcome = asyncio.run(learning.learn_from_run(config, parent, console))
    merge_summary(parent.summary_path, learning="")
    newer = render_learning(outcome.model_copy(update={"terminal_delivery": "failed"}))

    def complete_before_repair(path, **changes):
        merge_summary(path, learning=newer)
        return merge_summary(path, **changes)

    monkeypatch.setattr(history, "merge_summary", complete_before_repair)
    record = exact_run(parent.state_dir, parent.plan.run_key_name)
    asyncio.run(historical_report(tmp_path, record, console))
    assert parent.summary_path.read_text().endswith(newer)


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
            assert "learning attempt is active" in report_console.file.getvalue()
        finally:
            release.set()
            await learner
        return learner.result()

    outcome = asyncio.run(interleave())

    assert outcome.report_status == "finalized"
    assert outcome.proposals[0].disposition == "saved"
    assert parent.summary_path.read_text().endswith(render_learning(outcome))


def test_reader_displays_receipt_finalized_before_attempt_acquisition(
    tmp_path, monkeypatch
):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    prepared_receipts = []
    persist_receipt = learning_report.persist_receipt

    def remember_prepared(results, outcome):
        saved = persist_receipt(results, outcome)
        if saved and outcome.report_status == "prepared":
            prepared_receipts.append((results / "memory-learning.json").read_bytes())
        return saved

    monkeypatch.setattr(learning_report, "persist_receipt", remember_prepared)
    finalized = asyncio.run(learning.learn_from_run(config, parent, console))
    assert finalized.report_status == "finalized"
    receipt = parent.results_dir / "memory-learning.json"
    finalized_bytes = receipt.read_bytes()
    receipt.write_bytes(prepared_receipts[-1])
    assert read_outcome(parent.results_dir).report_status == "prepared"
    retained_summary = parent.summary_path.read_bytes()

    @asynccontextmanager
    async def finalize_before_acquisition(stages):
        receipt.write_bytes(finalized_bytes)
        async with extraction_attempt(stages):
            yield

    monkeypatch.setattr(history, "extraction_attempt", finalize_before_acquisition)
    record = exact_run(parent.state_dir, parent.plan.run_key_name)
    report_console = Console(file=StringIO())
    asyncio.run(historical_report(tmp_path, record, report_console))

    output = report_console.file.getvalue()
    assert render_learning(finalized) in output
    assert "receipt repaired" not in output
    assert receipt.read_bytes() == finalized_bytes
    assert parent.summary_path.read_bytes() == retained_summary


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
        assert "0 newly emitted proposals" in output
        assert outcome.proposals[0].markdown in output
        assert "learning attempt is active" not in output
    assert (parent.results_dir / "memory-learning.json").read_bytes() == receipt
    assert parent.summary_path.read_bytes() == summary


@pytest.mark.parametrize("damage", ["invalid-utf8", "oversized", "missing-plan"])
def test_exact_run_displays_the_verified_receipt_when_the_summary_is_unavailable(
    tmp_path, monkeypatch, damage
):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    outcome = asyncio.run(learning.learn_from_run(config, parent, console))
    if damage == "missing-plan":
        parent.summary_path.unlink()
        (parent.stages_dir / preflight_plan_relative_path()).unlink()
    elif damage == "invalid-utf8":
        parent.summary_path.write_bytes(b"\xff")
    else:
        with parent.summary_path.open("wb") as stream:
            stream.truncate(REPORT_LIMIT + 1)
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        app, ["memory", "report", "--run", parent.plan.run_key_name]
    )
    assert result.exit_code == 0, result.output
    assert "0 newly emitted proposals" in result.output
    assert "summary could not be read or repaired" in result.output
    assert outcome.proposals[0].markdown in result.output
    assert read_outcome(parent.results_dir) == outcome


@pytest.mark.parametrize(
    "case", ["finalized", "unsaved", "interrupted", "wrong-summary", "foreign-attempt"]
)
def test_moved_project_displays_only_finalized_reports_read_only(
    tmp_path, monkeypatch, case
):
    project = tmp_path / "original"
    project.mkdir()
    config, parent, packet, fixtures, console = setup_parent(project)
    write_extraction(fixtures, packet, conflicts_with_current_memory=case == "unsaved")
    if case == "interrupted":
        monkeypatch.setattr(
            learning, "finalize_delivery", Mock(side_effect=InterruptedError)
        )
        with pytest.raises(InterruptedError):
            asyncio.run(learning.learn_from_run(config, parent, console))
    else:
        outcome = asyncio.run(learning.learn_from_run(config, parent, console))
        if case in {"wrong-summary", "foreign-attempt"}:
            receipt = parent.results_dir / "memory-learning.json"
            data = json.loads(receipt.read_bytes())
            if case == "wrong-summary":
                data["summary_path"] = str(project / "other.md")
            else:
                data["identity"]["attempt_id"] = "0" * 32
            receipt.write_bytes(json.dumps(data).encode())

    moved = project.rename(tmp_path / "moved")
    monkeypatch.chdir(moved)
    before = filesystem_snapshot(moved)
    result = CliRunner().invoke(
        app, ["memory", "report", "--run", parent.plan.run_key_name]
    )
    if case in {"finalized", "unsaved"}:
        assert result.exit_code == 0, result.output
        (proposal,) = outcome.proposals
        assert proposal.markdown in result.output
        if case == "unsaved":
            assert proposal.disposition == "unsaved"
            target = moved / ".crewplane/memory/MEMORY.md"
            assert f"copy the complete lesson to {target}." in result.output
            assert proposal.intended_path not in result.output
        assert "0 newly emitted proposals" in result.output
        assert str(moved / parent.summary_path.relative_to(project)) in result.output
        assert (
            str(
                moved / parent.results_dir.relative_to(project) / "memory-learning.json"
            )
            in result.output
        )
    else:
        assert result.exit_code == 1, result.output
        assert "original" in result.output
        assert "Keep protected project reads." not in result.output
    assert filesystem_snapshot(moved) == before
    assert not project.exists()


@pytest.mark.parametrize("damage", ["missing", "unreadable"])
def test_moved_project_uses_current_manual_destination_from_summary_only(
    tmp_path, monkeypatch, damage
):
    project = tmp_path / "original"
    project.mkdir()
    config, parent, packet, fixtures, console = setup_parent(project)
    original_target = project / ".crewplane/memory/MEMORY.md"
    old_instruction = (
        f"To apply manually, review and copy the complete lesson to {original_target}."
    )
    write_extraction(
        fixtures,
        packet,
        body=f"Keep protected project reads.\n\nIntended destination: {original_target}\n{old_instruction}",
        conflicts_with_current_memory=True,
    )
    outcome = asyncio.run(learning.learn_from_run(config, parent, console))
    (proposal,) = outcome.proposals
    assert proposal.disposition == "unsaved"
    assert old_instruction in proposal.markdown
    receipt = parent.results_dir / "memory-learning.json"
    if damage == "missing":
        receipt.unlink()
    else:
        receipt.write_bytes(b"\xff")

    moved = project.rename(tmp_path / "moved")
    monkeypatch.chdir(moved)
    before = filesystem_snapshot(moved)
    result = CliRunner().invoke(
        app, ["memory", "report", "--run", parent.plan.run_key_name]
    )

    assert result.exit_code == 0, result.output
    assert "Summary is the only surviving learning copy" in result.output
    target = moved / ".crewplane/memory/MEMORY.md"
    assert f"copy the complete lesson to {target}." in result.output
    assert f"Intended destination: {target}" in result.output
    assert proposal.markdown in result.output
    assert result.output.count(old_instruction) == 1
    assert filesystem_snapshot(moved) == before
    assert not project.exists()


@pytest.mark.parametrize(
    ("source_changed", "missing_closing_newline"),
    [(False, False), (True, False), (True, True)],
    ids=["saved", "source-conflict", "source-conflict-missing-newline"],
)
def test_exact_run_repairs_pending_receipt_without_overwriting_newer_summary(
    tmp_path, monkeypatch, source_changed, missing_closing_newline
):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    write_receipt = learning_report.save_outcome

    def fail_final_write(directory, outcome):
        if outcome.report_status != "prepared":
            raise PermissionError("transient receipt finalization error")
        write_receipt(directory, outcome)

    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    save = learning.save_lessons

    async def edit_before_save(baseline, outcome, results, learning_enabled):
        canonical.write_bytes(
            canonical.read_bytes() + b"\n## Manual edit\n\nKeep this.\n"
        )
        return await save(baseline, outcome, results, learning_enabled)

    with monkeypatch.context() as patch:
        patch.setattr(learning_report, "save_outcome", fail_final_write)
        if source_changed:
            patch.setattr(learning, "save_lessons", edit_before_save)
        outcome = asyncio.run(learning.learn_from_run(config, parent, console))
    proposal = outcome.proposals[0]
    assert proposal.disposition == ("unsaved" if source_changed else "saved")
    if source_changed:
        assert proposal.reason == "source_changed"
        assert not (parent.results_dir / "memory-write.json").exists()
    assert read_outcome(parent.results_dir).report_status == "prepared"
    newer = parent.summary_path.read_bytes()
    if missing_closing_newline:
        assert newer.endswith(LEARNING_END.encode())
        newer = newer.removesuffix(b"\n")
        parent.summary_path.write_bytes(newer)
    original = canonical.read_bytes()

    monkeypatch.chdir(tmp_path)
    for attempt in range(2):
        result = CliRunner().invoke(
            app, ["memory", "report", "--run", parent.plan.run_key_name]
        )
        assert result.exit_code == 0, result.output
        assert "0 newly emitted proposals" in result.output, attempt
        assert outcome.proposals[0].markdown in result.output
        assert "Learning receipt repaired" in result.output
        assert "Receipt: finalized" in result.output
        assert "Receipt: failed" not in result.output
        assert "Delivery failures: receipt finalization" in result.output
        assert parent.summary_path.read_bytes() == newer
        assert canonical.read_bytes() == original

        repaired = read_outcome(parent.results_dir)
        assert repaired.report_status == "finalized"
        assert repaired.proposals == outcome.proposals
        assert repaired.summary_delivery == outcome.summary_delivery
        assert repaired.terminal_delivery == outcome.terminal_delivery
        assert repaired.prepared_copies == outcome.prepared_copies
        assert repaired.delivery_errors == outcome.delivery_errors


@pytest.mark.parametrize(
    "suffix",
    [
        "",
        "<!-- delivery revision 2 -->\n",
        "<!-- delivery revision invalid -->\n" + LEARNING_END,
        "<!-- delivery revision 2 -->\n" + LEARNING_END,
    ],
    ids=["header-only", "missing-end", "invalid-revision", "missing-proposal"],
)
def test_exact_run_recovers_prepared_receipt_when_summary_is_incomplete(
    tmp_path, monkeypatch, suffix
):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    with monkeypatch.context() as interrupted:
        interrupted.setattr(
            learning, "finalize_delivery", Mock(side_effect=InterruptedError)
        )
        with pytest.raises(InterruptedError):
            asyncio.run(learning.learn_from_run(config, parent, console))
    prepared = read_outcome(parent.results_dir)
    assert prepared.report_status == "prepared"
    (proposal,) = prepared.proposals
    execution, _ = split_learning_summary(parent.summary_path.read_text())
    fragment = (
        LEARNING_START
        + f"<!-- attempt {prepared.identity.attempt_id} finalized -->\n"
        + suffix
    )
    parent.summary_path.write_bytes((execution + fragment).encode())

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        app, ["memory", "report", "--run", parent.plan.run_key_name]
    )

    assert result.exit_code == 0, result.output
    assert proposal.markdown in result.output
    assert proposal.markdown in parent.summary_path.read_text()
    recovered = read_outcome(parent.results_dir)
    assert recovered.report_status == "finalized"
    assert recovered.proposals[0].disposition == "saved"


@pytest.mark.parametrize("remove_proposal", [False, True])
def test_exact_run_verifies_newer_summary_before_showing_it(
    tmp_path, monkeypatch, remove_proposal
):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)

    persist = learning_report.persist_summary

    def interrupt_after_summary(stages, outcome):
        written = persist(stages, outcome)
        if written and outcome.delivery_revision == 2:
            raise InterruptedError
        return written

    with monkeypatch.context() as interrupted:
        interrupted.setattr(learning_report, "persist_summary", interrupt_after_summary)
        with pytest.raises(InterruptedError):
            asyncio.run(learning.learn_from_run(config, parent, console))
    finalized = read_outcome(parent.results_dir)
    assert finalized.report_status == "finalized"
    assert finalized.delivery_revision == 1
    (proposal,) = finalized.proposals
    assert proposal.disposition == "saved"
    execution, section = split_learning_summary(parent.summary_path.read_text())
    assert "<!-- delivery revision 2 -->" in section
    assert proposal.markdown in section
    if remove_proposal:
        section = section.replace(proposal.markdown, "", 1)
        parent.summary_path.write_bytes((execution + section).encode())
    before = parent.summary_path.read_bytes()

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        app, ["memory", "report", "--run", parent.plan.run_key_name]
    )

    assert result.exit_code == 0, result.output
    assert "0 newly emitted proposals" in result.output
    assert proposal.markdown in result.output
    assert "Receipt: finalized" in result.output
    if remove_proposal:
        assert "Showing the retained receipt" in result.output
    else:
        assert "Summary: finalized" in result.output
    assert parent.summary_path.read_bytes() == before
    assert read_outcome(parent.results_dir) == finalized


def test_prepared_summary_over_byte_limit_cannot_authorize_a_save(tmp_path):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    original = canonical.read_bytes()
    summary = parent.summary_path.read_bytes() + b"\n"
    fill = REPORT_LIMIT - 1 - len(summary)
    summary += "é".encode() * (fill // 2) + b"x" * (fill % 2)
    parent.summary_path.write_bytes(summary)

    outcome = asyncio.run(learning.learn_from_run(config, parent, console))

    assert canonical.read_bytes() == original
    assert parent.summary_path.read_bytes() == summary
    assert not (parent.results_dir / JOURNAL).exists()
    assert outcome.summary_delivery == "failed"
    assert "summary preparation" in outcome.delivery_errors
    receipt = read_outcome(parent.results_dir)
    assert receipt.proposals[0].disposition == "unsaved"
    assert receipt.proposals[0].reason == "report_persistence_failed"
    assert "Keep protected project reads." in receipt.proposals[0].markdown


@pytest.mark.parametrize(
    "damage", ["truncated", "invalid-utf8", "oversized", "foreign-summary"]
)
def test_exact_run_uses_only_an_attempt_matched_summary_when_receipt_is_unreadable(
    tmp_path, monkeypatch, damage
):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    outcome = asyncio.run(learning.learn_from_run(config, parent, console))
    receipt = parent.results_dir / "memory-learning.json"
    if damage == "oversized":
        with receipt.open("wb") as stream:
            stream.truncate(REPORT_LIMIT + 1)
    elif damage == "invalid-utf8":
        receipt.write_bytes(b"\xff")
    else:
        receipt.write_bytes(b'{"identity":')
        if damage == "foreign-summary":
            parent.summary_path.write_bytes(
                parent.summary_path.read_bytes().replace(
                    f"<!-- attempt {outcome.identity.attempt_id} ".encode(),
                    b"<!-- attempt " + b"0" * 32 + b" ",
                )
            )

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        app, ["memory", "report", "--run", parent.plan.run_key_name]
    )

    assert "original learning receipt could not be read" in result.output
    if damage == "foreign-summary":
        assert result.exit_code == 1
        assert "does not match the original attempt" in result.output
        assert outcome.proposals[0].markdown not in result.output
    else:
        assert result.exit_code == 0, result.output
        assert "Summary is the only surviving learning copy" in result.output
        assert outcome.proposals[0].markdown in result.output


@pytest.mark.parametrize("copy", ["receipt", "summary"])
def test_exact_run_uses_adapter_summary_locator(tmp_path, monkeypatch, copy):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    default = parent.summary_path
    summary = parent.stages_dir / "adapter-logs" / "execution.md"
    summary.parent.mkdir()
    default.rename(summary)
    outcome = asyncio.run(
        learning.learn_from_run(config, replace(parent, summary_path=summary), console)
    )
    if copy == "receipt":
        summary.unlink()
    else:
        (parent.results_dir / "memory-learning.json").unlink()
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        app, ["memory", "report", "--run", parent.plan.run_key_name]
    )
    assert result.exit_code == 0, result.output
    assert str(summary) in result.output
    assert outcome.proposals[0].markdown in summary.read_text()
    assert not default.exists()


@pytest.mark.parametrize(
    "case", ["confirmed", "ambiguous", "active", "foreign", "summary_only"]
)
def test_exact_run_reopens_original_report_without_replaying_learning(
    tmp_path, monkeypatch, case
):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    if case == "ambiguous":
        from crewplane.artifacts.memory import writer

        write_journal = writer.write_journal

        def lose_append_readback(results, journal):
            if journal.operations[0].observed:
                raise OSError("append observation could not be persisted")
            write_journal(results, journal)

        monkeypatch.setattr(writer, "write_journal", lose_append_readback)
    if case == "summary_only":
        monkeypatch.setattr(
            "crewplane.cli.memory.learning_report.save_outcome",
            Mock(side_effect=PermissionError),
        )
        asyncio.run(learning.learn_from_run(config, parent, console))
        assert not (parent.results_dir / "memory-learning.json").exists()
    else:
        with monkeypatch.context() as m:
            m.setattr(
                learning,
                "finalize_delivery",
                Mock(side_effect=InterruptedError("interrupted")),
            )
            with pytest.raises(InterruptedError):
                asyncio.run(learning.learn_from_run(config, parent, console))
        if case == "ambiguous":
            canonical.write_bytes(b"independent edit\n")
        elif case == "foreign":
            receipt = parent.results_dir / "memory-learning.json"
            data = json.loads(receipt.read_bytes())
            data["identity"]["run_id"] = "other"
            receipt.write_bytes(json.dumps(data).encode())
    monkeypatch.setattr(
        learning,
        "execute_extraction",
        Mock(side_effect=AssertionError("historical provider call")),
    )
    original = canonical.read_bytes()
    record = exact_run(parent.state_dir, parent.plan.run_key_name)

    async def open_report():
        if case == "active":
            async with extraction_attempt(parent.stages_dir):
                await historical_report(tmp_path, record, console)
        else:
            await historical_report(tmp_path, record, console)

    if case == "foreign":
        with pytest.raises(ValueError, match="identity"):
            asyncio.run(open_report())
    else:
        asyncio.run(open_report())
        assert "0 newly emitted proposals" in console.file.getvalue()
    assert canonical.read_bytes() == original
    if case in {"confirmed", "ambiguous"}:
        outcome = read_outcome(parent.results_dir)
        assert outcome.proposals[0].disposition == (
            "saved" if case == "confirmed" else "save_unconfirmed"
        )
        assert (
            outcome.proposals[0].markdown
            in (parent.stages_dir / "logs/summary.md").read_text()
        )
        before = (parent.results_dir / "memory-learning.json").read_bytes()
        asyncio.run(open_report())
        assert (parent.results_dir / "memory-learning.json").read_bytes() == before
    elif case == "active":
        assert read_outcome(parent.results_dir).report_status == "prepared"
    elif case == "summary_only":
        assert "only surviving" in console.file.getvalue()
        assert (
            "To apply manually" in (parent.stages_dir / "logs/summary.md").read_text()
        )


def test_reopen_original_key_after_publication_changes_next_plan_signature(
    tmp_path, monkeypatch
):
    from rich.console import Console
    from typer.testing import CliRunner

    from crewplane.cli.app import app
    from crewplane.cli.run.preflight import compile_workflow_preview
    from crewplane.core.preflight.source import PreflightWorkflowSource
    from tests.integration.cli.workflow_runner_support import runner_workflow

    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    with monkeypatch.context() as interrupted:
        interrupted.setattr(
            learning, "finalize_delivery", Mock(side_effect=InterruptedError)
        )
        with pytest.raises(InterruptedError):
            asyncio.run(learning.learn_from_run(config, parent, console))
    workflow = runner_workflow("Investigate protected reads.")
    workflow.nodes[0].memory = True
    source = PreflightWorkflowSource.from_workflow(
        workflow,
        root_workflow_path=tmp_path / "workflow.task.md",
        project_memory_enabled=True,
    )
    preview = compile_workflow_preview(
        config, source, Console(), True, "read_only", tmp_path
    )
    assert preview.workflow_signature != parent.plan.workflow_signature
    assert "Keep protected project reads." in preview.memory_selections[0].rendered
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    old = canonical.read_bytes()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        learning,
        "execute_extraction",
        Mock(side_effect=AssertionError("unexpected extraction")),
    )
    result = CliRunner().invoke(
        app, ["memory", "report", "--run", parent.plan.run_key_name]
    )
    assert result.exit_code == 0, result.output
    assert "0 newly emitted proposals" in result.output
    assert read_outcome(parent.results_dir).proposals[0].actual_paths == (
        str(canonical),
    )
    assert canonical.read_bytes() == old


@pytest.mark.race
@pytest.mark.parametrize("interrupt_delivery", [False, True])
@pytest.mark.parametrize("receipt_retained", [True, False], ids=["receipt", "summary"])
def test_deleted_append_before_move_copy_remains_historically_saved(
    tmp_path, monkeypatch, interrupt_delivery, receipt_retained
):
    from crewplane.artifacts.memory import organizer

    project = tmp_path / "original"
    project.mkdir()
    config, parent, packet, fixtures, console = setup_parent(project)
    canonical = project / ".crewplane/memory/MEMORY.md"
    topic = canonical.with_name("queues.md")
    topic.write_bytes(b"## Existing queues\n\nOld content.\n")
    before = topic.read_bytes()
    editor_content = b"# Project memory\n\nEdited before the move.\n"
    write_extraction(fixtures, packet, tags=("Queues",))
    publish = organizer.publish_operation

    def delete_before_copy(fd, snapshot, operation, data, learning_enabled):
        journal = read_journal(parent.results_dir)
        assert journal.operations[0].observed
        assert journal.operations[1].stage == operation.stage == "copy"
        assert b"Keep protected project reads." in canonical.read_bytes()
        canonical.write_bytes(editor_content)
        publish(fd, snapshot, operation, data, learning_enabled)

    monkeypatch.setattr(organizer, "publish_operation", delete_before_copy)
    if interrupt_delivery:
        with monkeypatch.context() as interrupted:
            interrupted.setattr(
                learning, "finalize_delivery", Mock(side_effect=InterruptedError)
            )
            with pytest.raises(InterruptedError):
                asyncio.run(learning.learn_from_run(config, parent, console))
        assert read_outcome(parent.results_dir).report_status == "prepared"
    else:
        report = asyncio.run(learning.learn_from_run(config, parent, console))
        assert report.counts()["saved_count"] == 1
        assert report.counts()["manual_action_count"] == 0
        assert report.proposals[0].current_location_unconfirmed

    monkeypatch.chdir(project)
    args = ["memory", "report", "--run", parent.plan.run_key_name]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    assert "0 newly emitted proposals" in result.output
    assert "Current location could not be confirmed." in result.output
    receipt = read_outcome(parent.results_dir)
    assert receipt.counts()["saved_count"] == 1
    assert receipt.counts()["manual_action_count"] == 0
    assert not receipt.proposals[0].actual_paths
    assert receipt.organization_status == "unconfirmed"
    reopened = CliRunner().invoke(app, args)
    assert reopened.exit_code == 0, reopened.output
    assert "Current location could not be confirmed." in reopened.output
    assert read_outcome(parent.results_dir) == receipt
    assert canonical.read_bytes() == editor_content
    assert topic.read_bytes() == before

    if not receipt_retained:
        (parent.results_dir / "memory-learning.json").unlink()
    monkeypatch.chdir(tmp_path)
    moved = project.rename(tmp_path / "moved")
    monkeypatch.chdir(moved)
    retained = filesystem_snapshot(moved)
    moved_report = CliRunner().invoke(app, args)

    assert moved_report.exit_code == 0, moved_report.output
    if not receipt_retained:
        assert "Summary is the only surviving learning copy" in moved_report.output
    source = canonical.relative_to(project).as_posix()
    destination = topic.relative_to(project).as_posix()
    assert (
        "Organization: unconfirmed Interrupted move. "
        f"From the checkout root, inspect {source} and {destination}."
    ) in moved_report.output
    assert receipt.proposals[0].markdown in moved_report.output
    assert filesystem_snapshot(moved) == retained


@pytest.mark.parametrize(
    ("interrupt_delivery", "edit_retained"),
    [
        (False, ""),
        (True, ""),
        pytest.param(True, "newline", marks=pytest.mark.race),
        pytest.param(True, "evidence_newline", marks=pytest.mark.race),
        pytest.param(True, "repaired_target", marks=pytest.mark.race),
        pytest.param(True, "scope", marks=pytest.mark.race),
    ],
)
def test_reports_locate_retained_save_and_duplicate_after_link_repair(
    tmp_path, monkeypatch, interrupt_delivery, edit_retained
):
    evidence_only = edit_retained == "evidence_newline"
    config, parent, packet, fixtures, console = setup_parent(
        tmp_path,
        evidence_link=(
            "[queues](../../memory/MEMORY.md#queue-handshake)\n"
            if evidence_only
            else ""
        ),
    )
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    canonical.write_bytes(
        b"# Project memory\n\n## Queue handshake\n\nTopic: Queues\n\nDrain the queue.\n\n"
        b"## Existing reads\n\nUse protected reads. See [queues](#queue-handshake).\n"
    )
    topic = canonical.with_name("queues.md")
    topic.write_bytes(b"## Existing queues\n\nKeep the queue bounded.\n")
    document = write_extraction(
        fixtures,
        packet,
        body=(
            "Keep protected reads."
            if evidence_only
            else "Keep protected reads. See [queues](#queue-handshake)."
        ),
    )
    duplicate = document.lessons[0].model_copy(
        update={
            "title": "Existing reads",
            "body": "Use protected reads. See [queues](#queue-handshake).",
        }
    )
    document = document.model_copy(update={"lessons": (*document.lessons, duplicate)})
    (fixtures / "extract.md").write_bytes(
        f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
    )
    if interrupt_delivery:
        with monkeypatch.context() as interrupted:
            interrupted.setattr(
                learning, "finalize_delivery", Mock(side_effect=InterruptedError)
            )
            with pytest.raises(InterruptedError):
                asyncio.run(learning.learn_from_run(config, parent, console))
        assert read_outcome(parent.results_dir).report_status == "prepared"
    else:
        report = asyncio.run(learning.learn_from_run(config, parent, console))
        assert report.proposals[1].disposition == "duplicate"
        assert report.proposals[1].actual_paths == (str(canonical),)

    assert canonical.read_bytes().count(b"[queues](queues.md#queue-handshake)") == 2
    assert b"Drain the queue." in topic.read_bytes()
    if edit_retained in {"newline", "evidence_newline"}:
        with canonical.open("ab") as file:
            file.write(b"\n")
    elif edit_retained == "repaired_target":
        canonical.write_bytes(
            canonical.read_bytes().replace(
                b"(queues.md#queue-handshake)", b"(other.md)"
            )
        )
    elif edit_retained == "scope":
        canonical.write_bytes(
            canonical.read_bytes().replace(
                b"# Project memory\n", b"# Production only\n"
            )
        )
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        app, ["memory", "report", "--run", parent.plan.run_key_name]
    )
    assert result.exit_code == 0, result.output
    recovered = read_outcome(parent.results_dir)
    assert recovered.organization_status == (
        "unconfirmed" if edit_retained else "succeeded"
    )
    saved, duplicate = recovered.proposals
    assert saved.disposition == "saved"
    assert duplicate.disposition == "duplicate"
    expected = (
        () if edit_retained in {"repaired_target", "scope"} else (str(canonical),)
    )
    assert saved.actual_paths == duplicate.actual_paths == expected
    journal = json.loads((parent.results_dir / JOURNAL).read_bytes())
    assert all("duplicate_repairs" not in op for op in journal["operations"])
    assert all(
        duplicate.proposal_id not in operation["proposals"]
        for operation in journal["operations"]
    )


@pytest.mark.race
@pytest.mark.parametrize(
    "invalid_topic",
    [b"<!-- crewplane:lesson -->\n", b"\xff"],
    ids=["delimiter", "utf8"],
)
@pytest.mark.parametrize("interrupt", [False, True], ids=["live", "reopened"])
def test_exact_run_confirms_append_when_a_duplicate_topic_cannot_be_parsed(
    tmp_path, monkeypatch, invalid_topic, interrupt
):
    from crewplane.artifacts.memory import writer

    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    topic = canonical.with_name("known.md")
    topic.write_bytes(b"## Existing reads\n\nUse protected reads.\n")
    intact = canonical.with_name("retained.md")
    intact.write_bytes(b"## Existing logs\n\nRecord verification.\n")
    document = write_extraction(fixtures, packet)
    duplicate = document.lessons[0].model_copy(
        update={"title": "Existing reads", "body": "Use protected reads."}
    )
    retained = duplicate.model_copy(
        update={"title": "Existing logs", "body": "Record verification."}
    )
    document = document.model_copy(
        update={"lessons": (*document.lessons, duplicate, retained)}
    )
    (fixtures / "extract.md").write_bytes(
        f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
    )
    write_journal = writer.write_journal

    def invalidate_topic_after_append(results, journal):
        if journal.operations[0].observed:
            topic.write_bytes(invalid_topic)
            if interrupt:
                raise RuntimeError("append readback could not be journaled")
        write_journal(results, journal)

    monkeypatch.setattr(writer, "write_journal", invalidate_topic_after_append)
    if interrupt:
        with pytest.raises(
            RuntimeError, match="append readback could not be journaled"
        ):
            asyncio.run(learning.learn_from_run(config, parent, console))
        journal = json.loads((parent.results_dir / JOURNAL).read_bytes())
        assert not journal["operations"][0]["observed"]
        monkeypatch.chdir(tmp_path)
        result = CliRunner().invoke(
            app, ["memory", "report", "--run", parent.plan.run_key_name]
        )
        assert result.exit_code == 0, result.output
    else:
        asyncio.run(learning.learn_from_run(config, parent, console))

    assert b"Keep protected project reads." in canonical.read_bytes()
    recovered = read_outcome(parent.results_dir)
    if not interrupt:
        assert recovered.organization_status == "deferred"
        assert "topic" in recovered.organization_reason.lower()
    assert recovered.counts()["manual_action_count"] == 0
    saved, duplicate, retained = recovered.proposals
    assert saved.disposition == "saved"
    assert saved.actual_paths == (str(canonical),)
    assert duplicate.disposition == "duplicate"
    assert not duplicate.actual_paths
    assert retained.disposition == "duplicate"
    assert retained.actual_paths == (str(intact),)


@pytest.mark.race
@pytest.mark.parametrize(
    "original_state",
    ["present", "absent", "unverified", "directory_symlink", "directory", "case_alias"],
)
def test_exact_run_checks_append_target_when_canonical_capture_is_unavailable(
    tmp_path, monkeypatch, original_state
):
    from crewplane.artifacts.memory import writer

    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    before = canonical.read_bytes()
    case_alias = canonical.with_name("memory.md")
    if original_state == "case_alias" and not case_alias.exists():
        pytest.skip("The test volume uses case-sensitive names.")
    if original_state != "present":
        canonical.unlink()
    unrelated = canonical.with_name("unrelated.md")
    unrelated.write_bytes(b"## Existing logs\n\nRecord verification.\n")
    write_extraction(fixtures, packet)

    def interrupt_before_append(fd, snapshot, operation, data, learning_enabled):
        del fd, snapshot, data, learning_enabled
        assert operation.stage == "append"
        if original_state == "directory_symlink":
            canonical.symlink_to(tmp_path, target_is_directory=True)
        elif original_state == "directory":
            canonical.mkdir()
        elif original_state == "case_alias":
            case_alias.write_bytes(before)
        else:
            unrelated.write_bytes(b"\xff")
        if original_state == "unverified":
            canonical.symlink_to(unrelated)
        raise RuntimeError("interrupted before replacement")

    monkeypatch.setattr(writer, "publish_operation", interrupt_before_append)
    with pytest.raises(RuntimeError, match="interrupted before replacement"):
        asyncio.run(learning.learn_from_run(config, parent, console))

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        app, ["memory", "report", "--run", parent.plan.run_key_name]
    )

    assert result.exit_code == 0, result.output
    recovered = read_outcome(parent.results_dir)
    assert recovered.report_status == "finalized"
    (proposal,) = recovered.proposals
    assert not proposal.actual_paths
    if original_state in {"unverified", "directory_symlink", "directory", "case_alias"}:
        assert proposal.disposition == "save_unconfirmed"
        assert proposal.reason == "inspect_before_copying"
        if original_state == "directory":
            assert canonical.is_dir()
        elif original_state == "case_alias":
            assert case_alias.read_bytes() == before
        else:
            assert canonical.is_symlink()
        return
    assert proposal.disposition == "unsaved"
    assert proposal.reason == "original_fingerprint_confirmed"
    if original_state == "present":
        assert canonical.read_bytes() == before
    else:
        assert not canonical.exists()


@pytest.mark.race
@pytest.mark.parametrize(
    ("published", "edited"),
    [(False, False), (True, False), (True, True)],
    ids=["before", "after", "after-with-edit"],
)
def test_exact_run_recovers_append_after_case_only_rename(
    tmp_path, monkeypatch, published, edited
):
    from crewplane.artifacts.memory import writer
    from crewplane.cli.memory.setup_project import initialize_directory

    initialize_directory(tmp_path)
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    alias = canonical.with_name("memory.md")
    if not alias.exists():
        pytest.skip("The test volume uses case-sensitive names.")
    duplicate_body = "Use [protected reads](#checks)."
    if not published:
        canonical.write_bytes(f"## Existing reads\n\n{duplicate_body}\n".encode())
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    document = write_extraction(fixtures, packet)
    if not published:
        duplicate = document.lessons[0].model_copy(
            update={"title": "Existing reads", "body": duplicate_body}
        )
        document = document.model_copy(
            update={"lessons": (*document.lessons, duplicate)}
        )
        (fixtures / "extract.md").write_bytes(
            f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
        )
    before = canonical.read_bytes()
    write_journal = writer.write_journal

    def interrupt_with_renamed_target(results, journal):
        observed = journal.operations[0].observed
        if not observed or edited:
            write_journal(results, journal)
        if observed == published:
            intermediate = canonical.with_name("rename.tmp")
            canonical.rename(intermediate)
            intermediate.rename(alias)
            if edited:
                with alias.open("ab") as stream:
                    stream.write(b"\n")
            raise RuntimeError("interrupted with a case-only rename")

    monkeypatch.setattr(writer, "write_journal", interrupt_with_renamed_target)
    with pytest.raises(RuntimeError, match="interrupted with a case-only rename"):
        asyncio.run(learning.learn_from_run(config, parent, console))
    assert {path.name for path in canonical.parent.glob("*.md")} == {"memory.md"}
    journal = json.loads((parent.results_dir / JOURNAL).read_bytes())
    assert journal["operations"][0]["observed"] == edited

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        app, ["memory", "report", "--run", parent.plan.run_key_name]
    )

    assert result.exit_code == 0, result.output
    recovered = read_outcome(parent.results_dir)
    proposal, *duplicates = recovered.proposals
    if published:
        assert not duplicates
        assert proposal.disposition == "saved"
        assert proposal.actual_paths == (str(alias),)
        assert recovered.counts()["manual_action_count"] == 0
    else:
        assert proposal.disposition == "unsaved"
        assert proposal.reason == "original_fingerprint_confirmed"
        assert not proposal.actual_paths
        assert recovered.counts()["manual_action_count"] == 1
        assert alias.read_bytes() == before
        (duplicate_proposal,) = duplicates
        assert duplicate_proposal.disposition == "duplicate"
        assert duplicate_proposal.actual_paths == (str(alias),)


@pytest.mark.race
@pytest.mark.parametrize("restore_canonical", [False, True])
@pytest.mark.parametrize("invalid_topic", [False, True])
def test_duplicate_only_pass_verifies_root_spelling_after_case_only_rename(
    tmp_path, monkeypatch, restore_canonical, invalid_topic
):
    from crewplane.cli.memory.setup_project import initialize_directory

    initialize_directory(tmp_path)
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    alias = canonical.with_name("memory.md")
    if not alias.exists():
        pytest.skip("The test volume uses case-sensitive names.")
    source, destination = (
        (alias, canonical) if restore_canonical else (canonical, alias)
    )
    if restore_canonical:
        _rename_root(canonical, alias)
    body = "Use [protected reads](#checks)."
    original = f"## Existing reads\n\n{body}\n".encode()
    source.write_bytes(original)
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    document = write_extraction(fixtures, packet)
    duplicate = document.lessons[0].model_copy(
        update={"title": "Existing reads", "body": body}
    )
    document = document.model_copy(update={"lessons": (duplicate,)})
    (fixtures / "extract.md").write_bytes(
        f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
    )
    extract = learning.execute_extraction

    async def rename_during_extraction(*args):
        _rename_root(source, destination)
        if invalid_topic:
            destination.with_name("unrelated.md").write_bytes(b"\xff")
        return await extract(*args)

    monkeypatch.setattr(learning, "execute_extraction", rename_during_extraction)

    report = asyncio.run(learning.learn_from_run(config, parent, console))

    (proposal,) = report.proposals
    assert proposal.disposition == "duplicate"
    assert proposal.actual_paths == (str(destination),)
    assert report.counts()["manual_action_count"] == 0
    assert f"Confirmed location: {destination}" in console.file.getvalue()
    assert read_outcome(parent.results_dir).proposals == report.proposals
    assert destination.read_bytes() == original
    assert {path.name for path in canonical.parent.glob("*.md")} == (
        {destination.name, "unrelated.md"} if invalid_topic else {destination.name}
    )
    assert not (parent.results_dir / JOURNAL).exists()


@pytest.mark.parametrize(
    "publication",
    ["none", "append", "organize", pytest.param("partial", marks=pytest.mark.race)],
)
@pytest.mark.parametrize("reverse", [False, True], ids=["lowercase", "uppercase"])
def test_fresh_pass_recognizes_topic_duplicate_after_root_rename(
    tmp_path, monkeypatch, publication, reverse
):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    alias = root.with_name("memory.md")
    if not alias.exists():
        pytest.skip("The test volume uses case-sensitive names.")
    root.write_bytes(b"# Project memory\n\n## Checks\n\nInspect the queue logs.\n")
    _rename_root(root, alias)
    if reverse:
        _rename_root(alias, root)
    observed = root if reverse else alias
    link_name = "MeMoRy.md"
    topic = root.with_name("queues.md")
    topic.write_bytes(
        f"## Existing reads\n\nUse [protected reads]({link_name}#checks).\n".encode()
    )
    document = write_extraction(
        fixtures, packet, tags=("Queues",) if publication == "organize" else ()
    )
    duplicate = document.lessons[0].model_copy(
        update={"title": "Existing reads", "body": "Use [protected reads](#checks)."}
    )
    lessons = (
        (duplicate,)
        if publication in {"none", "partial"}
        else (*document.lessons, duplicate)
    )
    document = document.model_copy(update={"lessons": lessons})
    (fixtures / "extract.md").write_bytes(
        f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
    )

    if publication == "partial":
        extract = learning.execute_extraction

        async def invalidate_unrelated_file(*args):
            root.with_name("unrelated.md").write_bytes(b"\xff")
            return await extract(*args)

        monkeypatch.setattr(learning, "execute_extraction", invalidate_unrelated_file)

    report = asyncio.run(learning.learn_from_run(config, parent, console))

    assert report.proposals[-1].disposition == "duplicate"
    assert report.proposals[-1].actual_paths == (str(topic),)
    assert report.counts()["manual_action_count"] == 0
    if publication in {"append", "organize"}:
        assert report.proposals[0].disposition == "saved"
        assert report.proposals[0].actual_paths == (
            str(topic if publication == "organize" else observed),
        )
    assert read_outcome(parent.results_dir).proposals == report.proposals


@pytest.mark.parametrize(
    "publication",
    [
        "append",
        "organize",
        "blocked",
        pytest.param("recover_append", marks=pytest.mark.race),
        pytest.param("recover_organized", marks=pytest.mark.race),
    ],
)
def test_same_extraction_duplicates_follow_the_verified_save(
    tmp_path, monkeypatch, publication
):
    from crewplane.artifacts.memory import organizer, writer

    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    organized = publication in {"organize", "recover_organized"}
    memory = tmp_path / ".crewplane/memory"
    destination = memory / ("queues.md" if organized else "MEMORY.md")
    if organized:
        destination.write_bytes(b"# Queues\n\nExisting queue checks.\n")
    elif publication == "blocked":
        destination.write_bytes(b"# Legacy platform\n\nFor version 1 only.\n")
    document = write_extraction(fixtures, packet, tags=("Queues",) if organized else ())
    lesson = document.lessons[0]
    document = document.model_copy(update={"lessons": (lesson, lesson)})
    (fixtures / "extract.md").write_bytes(
        f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
    )
    if publication.startswith("recover_"):
        publisher = organizer if organized else writer
        stage = "remove" if organized else "append"
        write_journal = publisher.write_journal

        def interrupt(results, journal):
            write_journal(results, journal)
            if (
                journal.operations[-1].stage == stage
                and journal.operations[-1].observed
            ):
                raise RuntimeError("interrupted after publication")

        monkeypatch.setattr(publisher, "write_journal", interrupt)
        with pytest.raises(RuntimeError, match="interrupted after publication"):
            asyncio.run(learning.learn_from_run(config, parent, console))
        record = exact_run(parent.state_dir, parent.plan.run_key_name)
        asyncio.run(historical_report(tmp_path, record, console))
        report = read_outcome(parent.results_dir)
    else:
        report = asyncio.run(learning.learn_from_run(config, parent, console))

    primary, duplicate = report.proposals
    assert duplicate.disposition == "duplicate"
    assert duplicate.duplicate_of == primary.proposal_id
    assert report.counts()["new_proposal_count"] == 1
    if publication == "blocked":
        assert primary.disposition == "unsaved"
        assert duplicate.actual_paths == ()
        assert report.counts()["manual_action_count"] == 1
    else:
        assert primary.disposition == "saved"
        assert duplicate.actual_paths == primary.actual_paths == (str(destination),)
        assert report.counts()["manual_action_count"] == 0
    assert read_outcome(parent.results_dir).proposals == report.proposals


@pytest.mark.race
@pytest.mark.parametrize("invalid_topic", [False, True])
@pytest.mark.parametrize("rename_directory", [False, True])
def test_duplicate_only_pass_verifies_observed_topic_spelling(
    tmp_path, monkeypatch, invalid_topic, rename_directory
):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    root = tmp_path / ".crewplane/memory"
    (root / "topics").mkdir()
    if not (root / "Topics").is_dir():
        pytest.skip("The test volume uses case-sensitive names.")
    topic = root / "topics/queues.md"
    original = b"## Existing reads\n\nUse protected reads.\n"
    topic.write_bytes(original)
    document = write_extraction(fixtures, packet)
    duplicate = document.lessons[0].model_copy(
        update={"title": "Existing reads", "body": "Use protected reads."}
    )
    document = document.model_copy(update={"lessons": (duplicate,)})
    (fixtures / "extract.md").write_bytes(
        f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
    )
    extract = learning.execute_extraction
    destination = (
        root / "Topics/queues.md" if rename_directory else topic.with_name("Queues.md")
    )

    async def rename_during_extraction(*args):
        if rename_directory:
            _rename_root(topic.parent, destination.parent)
        else:
            _rename_root(topic, destination)
        if invalid_topic:
            (root / "unrelated.md").write_bytes(b"\xff")
        return await extract(*args)

    monkeypatch.setattr(learning, "execute_extraction", rename_during_extraction)

    report = asyncio.run(learning.learn_from_run(config, parent, console))

    (proposal,) = report.proposals
    assert proposal.disposition == "duplicate"
    assert proposal.actual_paths == (str(destination),)
    assert read_outcome(parent.results_dir).proposals == report.proposals
    assert destination.read_bytes() == original


def _rename_root(source, destination):
    intermediate = source.with_name("rename.tmp")
    source.rename(intermediate)
    intermediate.rename(destination)


@pytest.mark.race
@pytest.mark.parametrize("interrupt", [False, True], ids=["live", "recover"])
def test_renamed_append_retains_saved_and_stationary_duplicate_locations(
    tmp_path, monkeypatch, interrupt
):
    from crewplane.artifacts.memory import writer

    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    alias = canonical.with_name("memory.md")
    if not alias.exists():
        pytest.skip("The test volume uses case-sensitive names.")
    canonical.write_bytes(b"# Project memory\n\n## Checks\n\nRecord queue health.\n")
    topic = canonical.with_name("queues.md")
    topic_before = b"## Existing reads\n\nUse [protected reads](MEMORY.md#checks).\n"
    topic.write_bytes(topic_before)
    document = write_extraction(fixtures, packet, tags=("Queues",))
    duplicate = document.lessons[0].model_copy(
        update={
            "title": "Existing reads",
            "body": "Use [protected reads](#checks).",
            "tags": (),
        }
    )
    document = document.model_copy(update={"lessons": (*document.lessons, duplicate)})
    (fixtures / "extract.md").write_bytes(
        f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
    )
    write_journal = writer.write_journal

    def rename_after_append(results, journal):
        write_journal(results, journal)
        if journal.operations[0].observed:
            _rename_root(canonical, alias)
            with alias.open("ab") as stream:
                stream.write(b"\n")
            if interrupt:
                raise RuntimeError("interrupted after root rename")

    monkeypatch.setattr(writer, "write_journal", rename_after_append)
    if interrupt:
        with pytest.raises(RuntimeError, match="interrupted after root rename"):
            asyncio.run(learning.learn_from_run(config, parent, console))
        monkeypatch.chdir(tmp_path)
        result = CliRunner().invoke(
            app, ["memory", "report", "--run", parent.plan.run_key_name]
        )
        assert result.exit_code == 0, result.output
    else:
        report = asyncio.run(learning.learn_from_run(config, parent, console))
        assert report.organization_status == "deferred"
        assert f"Confirmed location: {alias}" in console.file.getvalue()

    report = read_outcome(parent.results_dir)
    assert report.report_status == "finalized"
    saved, existing = report.proposals
    assert saved.disposition == "saved"
    assert saved.actual_paths == (str(alias),)
    assert saved.markdown in alias.read_text()
    assert existing.disposition == "duplicate"
    assert existing.actual_paths == (str(topic),)
    assert report.counts()["manual_action_count"] == 0
    assert topic.read_bytes() == topic_before


@pytest.mark.parametrize("organize", [False, True])
def test_fresh_learning_uses_the_existing_root_spelling(
    tmp_path, monkeypatch, organize
):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    alias = canonical.with_name("memory.md")
    if not alias.exists():
        pytest.skip("The test volume uses case-sensitive names.")
    body = "Use [protected reads](#checks)."
    original = f"## Existing reads\n\n{body}\n".encode()
    canonical.write_bytes(original)
    _rename_root(canonical, alias)
    topic = alias.with_name("queues.md")
    if organize:
        topic.write_bytes(b"## Existing queues\n\nOld content.\n")
    document = write_extraction(fixtures, packet, tags=("Queues",) if organize else ())
    duplicate = document.lessons[0].model_copy(
        update={"title": "Existing reads", "body": body, "tags": ()}
    )
    document = document.model_copy(update={"lessons": (*document.lessons, duplicate)})
    (fixtures / "extract.md").write_bytes(
        f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
    )

    asyncio.run(learning.learn_from_run(config, parent, console))
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        app, ["memory", "report", "--run", parent.plan.run_key_name]
    )

    assert result.exit_code == 0, result.output
    report = read_outcome(parent.results_dir)
    saved, existing = report.proposals
    assert report.counts()["manual_action_count"] == 0
    assert saved.disposition == "saved"
    assert saved.intended_path == str(alias)
    destination = topic if organize else alias
    assert saved.actual_paths == (str(destination),)
    assert saved.markdown in destination.read_text()
    assert existing.disposition == "duplicate"
    assert existing.actual_paths == (str(alias),)
    assert alias.read_bytes().startswith(original)
    assert not any(entry.name == canonical.name for entry in alias.parent.iterdir())
    assert read_journal(parent.results_dir).operations[0].path == alias.name


@pytest.mark.race
def test_exact_run_keeps_root_duplicate_after_rename_before_organizer_copy(
    tmp_path, monkeypatch
):
    from crewplane.artifacts.memory import organizer

    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    alias = canonical.with_name("memory.md")
    if not alias.exists():
        pytest.skip("The test volume uses case-sensitive names.")
    body = "Use [protected reads](#checks)."
    canonical.write_bytes(f"## Existing reads\n\n{body}\n".encode())
    topic = canonical.with_name("queues.md")
    topic_before = b"## Existing queues\n\nOld content.\n"
    topic.write_bytes(topic_before)
    document = write_extraction(fixtures, packet, tags=("Queues",))
    duplicate = document.lessons[0].model_copy(
        update={"title": "Existing reads", "body": body, "tags": ()}
    )
    document = document.model_copy(update={"lessons": (*document.lessons, duplicate)})
    (fixtures / "extract.md").write_bytes(
        f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
    )

    def interrupt_before_copy(fd, snapshot, operation, data, learning_enabled):
        del fd, snapshot, data, learning_enabled
        journal = read_journal(parent.results_dir)
        assert journal.operations[0].observed
        assert journal.operations[1].stage == operation.stage == "copy"
        _rename_root(canonical, alias)
        raise RuntimeError("interrupted before copy")

    monkeypatch.setattr(organizer, "publish_operation", interrupt_before_copy)
    with pytest.raises(RuntimeError, match="interrupted before copy"):
        asyncio.run(learning.learn_from_run(config, parent, console))
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        app, ["memory", "report", "--run", parent.plan.run_key_name]
    )

    assert result.exit_code == 0, result.output
    report = read_outcome(parent.results_dir)
    assert report.organization_status == "unconfirmed"
    saved, existing = report.proposals
    assert saved.disposition == "saved"
    assert saved.actual_paths == (str(alias),)
    assert existing.disposition == "duplicate"
    assert existing.actual_paths == (str(alias),)
    assert topic.read_bytes() == topic_before


@pytest.mark.race
@pytest.mark.parametrize("include_new_lesson", [False, True])
@pytest.mark.parametrize("delete_duplicate", [True, False])
def test_duplicate_location_is_verified_when_learning_has_no_saved_proposal(
    tmp_path, monkeypatch, include_new_lesson, delete_duplicate
):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    root_before = canonical.read_bytes()
    topic = canonical.with_name("known.md")
    topic.write_bytes(b"## Existing reads\n\nUse protected reads.\n")
    unrelated = canonical.with_name("unrelated.md")
    unrelated.write_bytes(b"## Existing logs\n\nRecord verification.\n")
    document = write_extraction(fixtures, packet)
    duplicate = document.lessons[0].model_copy(
        update={"title": "Existing reads", "body": "Use protected reads."}
    )
    lessons = (*document.lessons, duplicate) if include_new_lesson else (duplicate,)
    document = document.model_copy(update={"lessons": lessons})
    (fixtures / "extract.md").write_bytes(
        f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
    )
    extract = learning.execute_extraction

    async def edit_topic_during_extraction(*args):
        if delete_duplicate:
            topic.unlink()
        else:
            unrelated.write_bytes(b"\xff")
        return await extract(*args)

    monkeypatch.setattr(learning, "execute_extraction", edit_topic_during_extraction)

    report = asyncio.run(learning.learn_from_run(config, parent, console))

    duplicate = report.proposals[-1]
    assert duplicate.disposition == "duplicate"
    assert duplicate.actual_paths == (() if delete_duplicate else (str(topic),))
    assert (
        f"Confirmed location: {topic}" in console.file.getvalue()
    ) != delete_duplicate
    assert read_outcome(parent.results_dir).proposals == report.proposals
    assert canonical.read_bytes() == root_before
    assert not (parent.results_dir / JOURNAL).exists()
    if include_new_lesson:
        assert report.proposals[0].disposition == "unsaved"
        assert report.proposals[0].reason == "source_changed"
    else:
        assert report.counts()["manual_action_count"] == 0


@pytest.mark.race
@pytest.mark.parametrize("corpus_change", ["retained", "deleted", "unreadable"])
def test_reopened_duplicate_only_attempt_verifies_topic(
    tmp_path, monkeypatch, corpus_change
):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    topic = canonical.with_name("known.md")
    topic.write_bytes(b"## Existing reads\n\nUse protected reads.\n")
    document = write_extraction(fixtures, packet)
    duplicate = document.lessons[0].model_copy(
        update={"title": "Existing reads", "body": "Use protected reads."}
    )
    document = document.model_copy(update={"lessons": (duplicate,)})
    (fixtures / "extract.md").write_bytes(
        f"```crewplane-memory-candidates\n{document.model_dump_json()}\n```".encode()
    )

    monkeypatch.setattr(
        learning,
        "save_lessons",
        AsyncMock(side_effect=RuntimeError("interrupted after report preparation")),
    )
    with pytest.raises(RuntimeError, match="interrupted after report preparation"):
        asyncio.run(learning.learn_from_run(config, parent, console))
    prepared = read_outcome(parent.results_dir)
    assert prepared.report_status == "prepared"
    assert prepared.proposals[0].actual_paths == (str(topic),)
    assert not (parent.results_dir / JOURNAL).exists()
    if corpus_change == "deleted":
        topic.unlink()
    elif corpus_change == "unreadable":
        topic.with_name("unrelated.md").write_bytes(b"\xff")

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        app, ["memory", "report", "--run", parent.plan.run_key_name]
    )

    assert result.exit_code == 0, result.output
    recovered = read_outcome(parent.results_dir)
    assert recovered.report_status == "finalized"
    assert recovered.counts()["manual_action_count"] == 0
    (duplicate,) = recovered.proposals
    assert duplicate.disposition == "duplicate"
    assert duplicate.actual_paths == (
        () if corpus_change == "deleted" else (str(topic),)
    )
    assert (f"Confirmed location: {topic}" in result.output) == (
        corpus_change != "deleted"
    )


def test_duplicate_refresh_preserves_surviving_summary_payload_and_destination(
    tmp_path, monkeypatch
):
    from typer.testing import CliRunner

    from crewplane.cli.app import app
    from tests.integration.cli.test_memory_learning import (
        learning_project,
        prepare_extraction_fixture,
    )

    fixtures, config, workflow = learning_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    canonical = tmp_path / ".crewplane/memory/MEMORY.md"
    original = canonical.read_bytes()
    completed = []
    prepare_extraction_fixture(monkeypatch, fixtures, completed)
    monkeypatch.setattr(
        "crewplane.cli.memory.learning_report.save_outcome",
        Mock(side_effect=PermissionError),
    )
    args = ["run", "--tasks", str(workflow), "--config", str(config), "--no-live"]
    runner = CliRunner()
    first = runner.invoke(app, args)
    assert first.exit_code == 0, first.output
    parent = completed[0]
    summary = parent.stages_dir / "logs/summary.md"
    before = summary.read_text()
    second = runner.invoke(app, args)
    assert second.exit_code == 0, second.output
    assert "Identical context detected" in second.output
    assert (
        "0 newly emitted proposals" in second.output and str(summary) in second.output
    )
    assert "Keep protected project reads." in summary.read_text()
    assert f"copy the complete lesson to {canonical}" in summary.read_text()
    assert (
        before.partition("## Project memory")[2]
        == summary.read_text().partition("## Project memory")[2]
    )
    assert not (parent.results_dir / "memory-learning.json").exists()
    assert canonical.read_bytes() == original

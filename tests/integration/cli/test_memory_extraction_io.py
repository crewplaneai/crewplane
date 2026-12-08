import asyncio
import errno
import os
import subprocess
import sys
import tracemalloc
from dataclasses import replace
from io import StringIO
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import unquote, urlsplit

import pytest
from typer.testing import CliRunner

from crewplane.artifacts.memory import receipts, reports, writer
from crewplane.artifacts.run_history import exact_run
from crewplane.cli.app import app
from crewplane.cli.memory import learning_report
from crewplane.cli.memory.history import historical_report
from crewplane.cli.memory.learning import learn_from_run
from crewplane.cli.memory.preflight import prepare_project, score_roles
from crewplane.core.memory.generated_evidence import EVIDENCE_END
from crewplane.core.memory.learning import LearningIdentity, classify_candidates
from crewplane.core.memory.query import QueryContribution, build_query
from crewplane.core.memory.retrieval import RoleRetrieval
from crewplane.core.memory.sections import (
    parse_markdown,
    section_markdown,
)
from tests.helpers.memory_runtime import setup_parent, write_extraction
from tests.helpers.platforms import requires_project_memory

pytestmark = requires_project_memory


class ReportStream(StringIO):
    def __init__(self, failing_status):
        super().__init__()
        self.failing_status = failing_status
        self.pipe_closed = False

    def write(self, text):
        self.pipe_closed |= (
            "Report status: " in text
            if self.failing_status is None
            else f"Report status: {self.failing_status}" in text
        )
        return super().write(text)

    def flush(self):
        if self.pipe_closed:
            raise BrokenPipeError
        super().flush()


@pytest.mark.parametrize(
    "lock_state", ["unwritable", pytest.param("held", marks=pytest.mark.race)]
)
def test_extraction_lock_failure_reports_only_without_an_owner(
    tmp_path, monkeypatch, lock_state
):
    config, parent, _, _, console = setup_parent(tmp_path)
    initial_summary = parent.summary_path.read_bytes()
    initial_manifest = (parent.stages_dir / "manifests/run.json").read_bytes()

    async def learn_with_owner():
        async with receipts.extraction_attempt(parent.stages_dir) as owner:
            assert await learn_from_run(config, parent, console) is None
            assert owner.active

    if lock_state == "held":
        asyncio.run(learn_with_owner())
        assert reports.read_outcome(parent.results_dir) is None
        assert parent.summary_path.read_bytes() == initial_summary
        assert "learning attempt already exists" in console.file.getvalue()
    else:
        monkeypatch.setattr(
            receipts,
            "ensure_single_link_regular_file",
            Mock(
                side_effect=PermissionError(
                    errno.EACCES, "Cannot create extraction lock"
                )
            ),
        )
        outcome = asyncio.run(learn_from_run(config, parent, console))
        assert outcome is not None
        assert (outcome.extraction_status, outcome.extraction_reason_code) == (
            "failed",
            "attempt_unavailable",
        )
        assert not outcome.proposals and outcome.child_artifact is None
        assert reports.read_outcome(parent.results_dir) == outcome
        assert (
            b"Extraction: failed (attempt_unavailable)"
            in parent.summary_path.read_bytes()
        )
        assert "Learning failed" in console.file.getvalue()
        record = exact_run(parent.state_dir, parent.plan.run_key_name)
        asyncio.run(historical_report(tmp_path, record, console))
        assert "Historical learning report" in console.file.getvalue()
    assert (parent.stages_dir / "manifests/run.json").read_bytes() == initial_manifest


@pytest.mark.parametrize("error_code", ["ENOSPC", "EDQUOT"])
@pytest.mark.parametrize(
    ("failure", "journal_exists"),
    [("write_journal", False), ("guarded_write_bytes", True)],
    ids=["journal", "markdown-staging"],
)
def test_exhausted_storage_before_publication_reports_unsaved_lesson(
    tmp_path, monkeypatch, failure, journal_exists, error_code
):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    original = root.read_bytes()
    monkeypatch.setattr(
        writer,
        failure,
        Mock(side_effect=OSError(getattr(errno, error_code), "Storage exhausted")),
    )

    outcome = asyncio.run(learn_from_run(config, parent, console))

    (proposal,) = outcome.proposals
    assert (proposal.disposition, proposal.reason) == ("unsaved", "storage_full")
    assert not proposal.actual_paths
    assert root.read_bytes() == original
    assert reports.read_outcome(parent.results_dir) == outcome
    assert (parent.results_dir / reports.JOURNAL).exists() == journal_exists
    assert b"Disposition: unsaved storage_full" in parent.summary_path.read_bytes()
    assert "Disposition: unsaved storage_full" in console.file.getvalue()
    assert proposal.markdown in parent.summary_path.read_text()


def test_closed_process_stdout_does_not_fail_at_shutdown():
    reader, writer_fd = os.pipe()
    os.close(reader)
    try:
        completed = subprocess.run(
            [
                sys.executable,
                "-c",
                "from rich.console import Console; "
                "from crewplane.cli.memory.learning_report import emit; "
                "assert not emit(Console(), 'Report to a closed pipe')",
            ],
            stdout=writer_fd,
            stderr=subprocess.PIPE,
            timeout=10,
            check=False,
        )
    finally:
        os.close(writer_fd)
    assert completed.returncode == 0, completed.stderr.decode()


@pytest.mark.race
def test_stdout_closes_before_real_child_run(tmp_path):
    # Relay readiness through a bounded read. Closing only the output reader
    # leaves the child's stderr available for any assertion or traceback.
    from select import select

    fixture = Path(__file__).parents[2] / "fixtures/memory/closed_stdout_worker.py"
    with subprocess.Popen(
        [
            sys.executable,
            "-m",
            "tests.fixtures.memory.closed_stdout_worker",
            str(tmp_path),
        ],
        cwd=fixture.parents[3],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as child:
        stdin, stdout, stderr = child.stdin, child.stdout, child.stderr
        assert stdin is not None and stdout is not None and stderr is not None
        try:
            ready, _, _ = select([stdout], [], [], 20)
            assert ready and stdout.readline() == b"child starting\n"
            stdout.close()
            stdin.write(b"continue\n")
            stdin.flush()
            assert child.wait(timeout=20) == 0, stderr.read().decode()
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)


def test_missing_adapter_summary_directory_keeps_receipt_and_terminal(tmp_path):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    summary = parent.stages_dir / "adapter/summary.md"
    summary.parent.mkdir()
    parent.summary_path.rename(summary)
    summary.unlink()
    summary.parent.rmdir()
    parent = replace(parent, summary_path=summary)

    outcome = asyncio.run(learn_from_run(config, parent, console))
    assert outcome.extraction_status == "succeeded"
    assert outcome.summary_delivery == "failed"
    assert outcome.proposals[0].reason == "report_persistence_failed"
    assert outcome.proposals[0].markdown in console.file.getvalue()
    receipt = reports.read_outcome(parent.results_dir)
    assert receipt == outcome
    assert not summary.parent.exists()
    assert (
        outcome.proposals[0].markdown
        not in (tmp_path / ".crewplane/memory/MEMORY.md").read_text()
    )
    record = exact_run(parent.state_dir, parent.plan.run_key_name)
    asyncio.run(historical_report(tmp_path, record, console))
    assert outcome.proposals[0].markdown in console.file.getvalue()


@pytest.mark.parametrize(
    "case", ["original", "moved", "moved-unsaved", "missing-summary-newline"]
)
def test_reopen_preserves_summary_with_receipt_metadata_failure(
    tmp_path, monkeypatch, case
):
    project = tmp_path / "original"
    project.mkdir()
    config, parent, packet, fixtures, console = setup_parent(project)
    unsaved = case == "moved-unsaved"
    write_extraction(fixtures, packet, conflicts_with_current_memory=unsaved)
    original = learning_report.save_outcome
    finalized = 0

    def publish(directory, outcome):
        nonlocal finalized
        if outcome.report_status == "finalized":
            finalized += 1
            if finalized == 2:
                raise OSError("delivery metadata failure")
        original(directory, outcome)

    monkeypatch.setattr(learning_report, "save_outcome", publish)
    outcome = asyncio.run(learn_from_run(config, parent, console))
    (proposal,) = outcome.proposals
    assert proposal.disposition == ("unsaved" if unsaved else "saved")
    assert "receipt delivery metadata" in outcome.delivery_errors
    summary = parent.summary_path.relative_to(project)
    receipt = (parent.results_dir / reports.RECEIPT).relative_to(project)
    summary_before = (project / summary).read_bytes()
    receipt_before = (project / receipt).read_bytes()
    assert b"Delivery failures: receipt delivery metadata" in summary_before
    assert not reports.read_outcome(parent.results_dir).delivery_errors

    if case == "missing-summary-newline":
        assert summary_before.endswith(b"\n")
        summary_before = summary_before.removesuffix(b"\n")
        (project / summary).write_bytes(summary_before)
    if case in {"moved", "moved-unsaved"}:
        project = project.rename(tmp_path / "moved")
    monkeypatch.chdir(project)
    result = CliRunner().invoke(
        app, ["memory", "report", "--run", parent.plan.run_key_name]
    )

    assert result.exit_code == 0, result.output
    assert (project / summary).read_bytes() == summary_before
    assert (project / receipt).read_bytes() == receipt_before
    assert proposal.markdown in result.output
    if unsaved:
        target = project / ".crewplane/memory/MEMORY.md"
        assert f"copy the complete lesson to {target}." in result.output
        assert proposal.intended_path not in result.output
    if case == "missing-summary-newline":
        assert "Showing the retained receipt" in result.output
        assert "Report status: finalized" in result.output
    else:
        assert "Report status: partial" in result.output
        assert "Delivery failures: receipt delivery metadata" in result.output
    assert str(project / summary) in result.output
    assert str(project / receipt) in result.output


def test_summary_metadata_failure_keeps_first_summary_and_updates_receipt(
    tmp_path, monkeypatch
):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    original_emit = learning_report.emit
    original_merge = learning_report.merge_summary

    def skip_final_terminal(target, text):
        if "Report status: finalized" in text:
            return False
        return original_emit(target, text)

    def fail_summary_metadata(path, execution=None, learning=None, **options):
        if learning and "<!-- delivery revision 3 -->" in learning:
            raise OSError("summary metadata write unavailable")
        return original_merge(path, execution, learning, **options)

    monkeypatch.setattr(learning_report, "emit", skip_final_terminal)
    monkeypatch.setattr(learning_report, "merge_summary", fail_summary_metadata)

    outcome = asyncio.run(learn_from_run(config, parent, console))

    assert outcome.report_status == "partial"
    assert outcome.delivery_revision == 4
    assert outcome.terminal_delivery == "failed"
    assert outcome.delivery_errors == (
        "terminal finalization",
        "summary delivery metadata",
    )
    assert outcome.proposals[0].disposition == "saved"
    assert reports.read_outcome(parent.results_dir) == outcome
    first_summary = parent.summary_path.read_bytes()
    assert b"<!-- delivery revision 2 -->" in first_summary
    assert outcome.proposals[0].markdown.encode() in first_summary
    assert b"Delivery failures:" not in first_summary
    assert (
        "Learning summary delivery metadata could not be updated"
        in console.file.getvalue()
    )


def test_duplicate_comparison_preserves_human_qualifications_and_normalizes_crlf(
    tmp_path,
):
    _, parent, packet, fixtures, _ = setup_parent(tmp_path)
    candidate = write_extraction(fixtures, packet)
    target = tmp_path / ".crewplane/memory/MEMORY.md"
    identity = LearningIdentity(
        run_id=parent.plan.run_id,
        artifact_key=parent.plan.run_key_name,
        workflow_signature=parent.plan.workflow_signature,
        attempt_id="a" * 32,
    )
    (proposal,) = classify_candidates(candidate, packet, (), target, identity)
    atx_heading, _, body = proposal.markdown.partition("\n")
    underlined = atx_heading.removeprefix("## ") + "\n---\n" + body
    for markdown, expected in (
        (underlined, "duplicate"),
        (underlined.replace("\n---\n", "\n===\n", 1), "unsaved"),
        (f"# **{atx_heading[3:]}**\n{body}", "unsaved"),
        (underlined + "\n\nOnly for Linux.", "unsaved"),
        (proposal.markdown.replace("\n", "\r\n"), "duplicate"),
        (
            proposal.markdown.replace(EVIDENCE_END, "Only for Linux.\n" + EVIDENCE_END),
            "unsaved",
        ),
        (
            proposal.markdown.replace(
                EVIDENCE_END, EVIDENCE_END + "\n\nOnly for Linux."
            ),
            "unsaved",
        ),
    ):
        sections = section_markdown(target.name, markdown.encode())
        (revision,) = classify_candidates(candidate, packet, sections, target, identity)
        assert revision.disposition == expected


@pytest.mark.parametrize(
    ("body", "nested_target", "disposition"),
    [
        ("See [proof](checks.md).", "checks.md", "unsaved"),
        ("See [proof](checks.md).", "../checks.md", "duplicate"),
        ('See [runbook](/ops "Operations").', "/ops", "duplicate"),
        (
            'See [runbook](/ops/Restart_(Linux) "Operations").',
            "/ops/Restart_(Linux)",
            "duplicate",
        ),
        (
            'See [proof](checks_(Linux).md "Operations").',
            "../checks_(Linux).md",
            "duplicate",
        ),
        (
            'See [proof](checks_(Linux).md "Operations").',
            "checks_(Linux).md",
            "unsaved",
        ),
        (
            'See [runbook]( /ops/Restart_(Linux) "Operations").',
            "/ops/Restart_(Linux)",
            "duplicate",
        ),
        (
            'See [proof]( checks_(Linux).md "Operations").',
            "../checks_(Linux).md",
            "duplicate",
        ),
        (
            'See [proof]( checks_(Linux).md "Operations").',
            "checks_(Linux).md",
            "unsaved",
        ),
        ('See [proof](checks.md "Operations").', "../checks.md", "duplicate"),
        ('See [proof](checks.md "Operations").', "checks.md", "unsaved"),
        ('See <img srcset="checks.png 320w">.', "checks.png", "unsaved"),
        (
            r'See <img src="proof.png" style="background:url(proof.png); /* C:\logs */ color:red">.',
            "../proof.png",
            "duplicate",
        ),
        (
            r'See <img src="proof.png" style="background:url(proof.png); /* C:\logs */ color:red">'
            " and [runbook](/guide).",
            "../proof.png",
            "duplicate",
        ),
        (
            r'See [<img src="proof.png" style="background:url(proof.png); /* C:\logs */ color:red">](/guide).',
            "../proof.png",
            "duplicate",
        ),
        (
            'See <figure style="background-image:url(proof.png)">Proof</figure>.',
            "proof.png",
            "unsaved",
        ),
        (
            'See <figure style="background-image:url(proof.png)">Proof</figure>.',
            "../proof.png",
            "duplicate",
        ),
        (
            'See <img src="proof.png" style="background:url(proof.png)">.',
            "../proof.png",
            "duplicate",
        ),
        (
            'See <img src="proof.png" style="background:url(proof.png)">.',
            "proof.png",
            "unsaved",
        ),
        (
            'See <figure style="background-image:url(/proof.png)">Proof</figure>.',
            "/proof.png",
            "duplicate",
        ),
        ('See <a href="https://example.org/checks">proof</a>.', "checks", "duplicate"),
    ],
)
def test_novelty_comparison_uses_the_meaning_of_evidence_links(
    tmp_path, body, nested_target, disposition
):
    _, parent, packet, fixtures, _ = setup_parent(tmp_path)
    candidate = write_extraction(fixtures, packet, body=body)
    target = tmp_path / ".crewplane/memory/MEMORY.md"
    identity = LearningIdentity(
        run_id=parent.plan.run_id,
        artifact_key=parent.plan.run_key_name,
        workflow_signature=parent.plan.workflow_signature,
        attempt_id="a" * 32,
    )
    (root_proposal,) = classify_candidates(candidate, packet, (), target, identity)
    nested = (
        root_proposal.markdown.replace("](checks.md)", f"]({nested_target})")
        .replace('](checks.md "', f']({nested_target} "')
        .replace('](checks_(Linux).md "', f']({nested_target} "')
        .replace(']( checks_(Linux).md "', f']( {nested_target} "')
        .replace("url(proof.png)", f"url({nested_target})")
        .replace('src="proof.png"', f'src="{nested_target}"')
    )
    sections = section_markdown("linux/lessons.md", nested.encode())

    (proposal,) = classify_candidates(candidate, packet, sections, target, identity)
    assert proposal.disposition == disposition


def test_novelty_comparison_preserves_changes_to_escaped_link_examples(tmp_path):
    _, parent, packet, fixtures, _ = setup_parent(tmp_path)
    candidate = write_extraction(
        fixtures, packet, body=r'Print \[sample](a|b) and see [guide](a%7Cb "proof").'
    )
    target = tmp_path / ".crewplane/memory/MEMORY.md"
    identity = LearningIdentity(
        run_id=parent.plan.run_id,
        artifact_key=parent.plan.run_key_name,
        workflow_signature=parent.plan.workflow_signature,
        attempt_id="a" * 32,
    )
    (original,) = classify_candidates(candidate, packet, (), target, identity)
    sections = section_markdown(
        target.name, original.markdown.replace("a|b", "a%7Cb").encode()
    )

    (proposal,) = classify_candidates(candidate, packet, sections, target, identity)

    assert proposal.disposition == "unsaved"
    assert proposal.reason == "conflicting_current_memory"


@pytest.mark.parametrize("baseline_name", ["MEMORY.md", "queue.md", "topics/queue.md"])
@pytest.mark.parametrize("baseline_attribute", ["href", 'href=""'])
def test_novelty_comparison_resolves_document_relative_html_self_links(
    tmp_path, baseline_name, baseline_attribute
):
    _, parent, packet, fixtures, _ = setup_parent(tmp_path)
    candidate = write_extraction(
        fixtures, packet, body="See <a href>this runbook</a> for retries."
    )
    target = tmp_path / ".crewplane/memory/MEMORY.md"
    identity = LearningIdentity(
        run_id=parent.plan.run_id,
        artifact_key=parent.plan.run_key_name,
        workflow_signature=parent.plan.workflow_signature,
        attempt_id="a" * 32,
    )
    (baseline,) = classify_candidates(candidate, packet, (), target, identity)
    sections = section_markdown(
        baseline_name,
        baseline.markdown.replace("<a href>", f"<a {baseline_attribute}>").encode(),
    )

    (proposal,) = classify_candidates(candidate, packet, sections, target, identity)

    if baseline_name == target.name:
        assert proposal.disposition == "duplicate"
        assert proposal.actual_paths == (str(target),)
    else:
        assert proposal.disposition == "unsaved"
        assert proposal.reason == "conflicting_current_memory"
        assert "See <a href>this runbook</a>" in proposal.markdown


def test_classification_bounds_repeated_reference_destinations(tmp_path):
    _, parent, packet, fixtures, _ = setup_parent(tmp_path)
    candidate = write_extraction(
        fixtures, packet, body="Read [proof].\n\n[proof]: checks.md"
    )
    target = tmp_path / ".crewplane/memory/MEMORY.md"
    identity = LearningIdentity(
        run_id=parent.plan.run_id,
        artifact_key=parent.plan.run_key_name,
        workflow_signature=parent.plan.workflow_signature,
        attempt_id="a" * 32,
    )
    (proposed,) = classify_candidates(candidate, packet, (), target, identity)
    path = ("p" * 99 + "/") * 32 + "queue.md"
    data = (
        proposed.markdown.split("\n", 1)[0]
        + "\n\n"
        + "Read [proof].\n" * 8_000
        + "\n[proof]: checks.md\n"
    )
    sections = section_markdown(path, data.encode())

    tracemalloc.start()
    try:
        (proposal,) = classify_candidates(candidate, packet, sections, target, identity)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert proposal.disposition == "unsaved"
    assert proposal.reason == "conflicting_current_memory"
    assert peak < 20 * 1024**2


@pytest.mark.parametrize(
    ("root_link", "topic_link", "disposition"),
    [
        ("run.log", "run.log", "unsaved"),
        ("run.log", "../run.log", "duplicate"),
        ("/archive/run.log", "/archive/run.log", "duplicate"),
    ],
)
@pytest.mark.parametrize(
    ("root_location", "topic_location"),
    [
        ("evidence", "evidence"),
        ("body", "body"),
        ("quote", "quote"),
        ("body", "evidence"),
        ("evidence", "body"),
    ],
)
def test_multiline_assertion_reference_uses_its_resolved_binding(
    tmp_path, root_link, topic_link, disposition, root_location, topic_location
):
    _, parent, packet, fixtures, _ = setup_parent(tmp_path)
    candidate = write_extraction(fixtures, packet, body="Read the [build\nlog].")
    target = tmp_path / ".crewplane/memory/MEMORY.md"
    topic = target.parent / "topics/queue.md"
    identity = LearningIdentity(
        run_id=parent.plan.run_id,
        artifact_key=parent.plan.run_key_name,
        workflow_signature=parent.plan.workflow_signature,
        attempt_id="a" * 32,
    )

    def with_definition(link: str, definition_location: str):
        definition = f"[build log]: {link}"
        if definition_location != "evidence":
            if definition_location == "quote":
                definition = f"> [build log]:\n>   {link}"
            return write_extraction(
                fixtures, packet, body=f"Read the [build\nlog].\n\n{definition}"
            ), packet
        evidence = packet.evidence[0].model_copy(update={"provenance": (definition,)})
        return candidate, packet.model_copy(update={"evidence": (evidence,)})

    topic_candidate, topic_packet = with_definition(topic_link, topic_location)
    (baseline,) = classify_candidates(
        topic_candidate, topic_packet, (), topic, identity
    )
    sections = section_markdown("topics/queue.md", baseline.markdown.encode())

    root_candidate, root_packet = with_definition(root_link, root_location)
    (proposal,) = classify_candidates(
        root_candidate, root_packet, sections, target, identity
    )

    assert proposal.disposition == disposition
    assert proposal.actual_paths == (
        (str(topic),) if disposition == "duplicate" else ()
    )
    definition = (
        f"> [build log]:\n>   {root_link}"
        if root_location == "quote"
        else f"[build log]: {root_link}"
    )
    assert definition in proposal.markdown


@pytest.mark.parametrize("definition_in_body", [False, True])
def test_repositioning_reference_definition_preserves_assertion_block_structure(
    tmp_path, definition_in_body
):
    _, parent, packet, fixtures, _ = setup_parent(tmp_path)
    target = tmp_path / ".crewplane/memory/MEMORY.md"
    topic = target.parent / "topics/queue.md"
    identity = LearningIdentity(
        run_id=parent.plan.run_id,
        artifact_key=parent.plan.run_key_name,
        workflow_signature=parent.plan.workflow_signature,
        attempt_id="a" * 32,
    )
    definition = "[proof]: /run.log"
    code = write_extraction(
        fixtures, packet, body=f"Consult [proof].\n> {definition}\n    queueRestart"
    )
    evidence = packet.evidence[0].model_copy(update={"provenance": (definition,)})
    evidence_packet = packet.model_copy(update={"evidence": (evidence,)})
    prose = write_extraction(
        fixtures, evidence_packet, body="Consult [proof].\n    queueRestart"
    )
    authored = (code, packet)
    generated = (prose, evidence_packet)
    recorded, incoming = (
        (generated, authored) if definition_in_body else (authored, generated)
    )
    (baseline,) = classify_candidates(*recorded, (), topic, identity)
    sections = section_markdown("topics/queue.md", baseline.markdown.encode())

    (proposal,) = classify_candidates(*incoming, sections, target, identity)

    assert proposal.disposition == "unsaved"
    assert proposal.reason == "conflicting_current_memory"
    assert "    queueRestart" in proposal.markdown
    assert not proposal.actual_paths


@pytest.mark.parametrize("prose_first", [False, True])
def test_repositioning_definition_cannot_move_an_instruction_between_blocks(
    tmp_path, prose_first
):
    _, parent, packet, fixtures, _ = setup_parent(tmp_path)
    target = tmp_path / ".crewplane/memory/MEMORY.md"
    identity = LearningIdentity(
        run_id=parent.plan.run_id,
        artifact_key=parent.plan.run_key_name,
        workflow_signature=parent.plan.workflow_signature,
        attempt_id="a" * 32,
    )
    definition = "> [proof]: /run.log"
    code = f"Consult [proof].\n{definition}\n    queueRestart\n    verifyLease"
    prose = f"Consult [proof].\n    queueRestart\n{definition}\n    verifyLease"
    recorded, incoming = (prose, code) if prose_first else (code, prose)
    candidate = write_extraction(fixtures, packet, body=recorded)
    (baseline,) = classify_candidates(candidate, packet, (), target, identity)
    sections = section_markdown(target.name, baseline.markdown.encode())
    candidate = write_extraction(fixtures, packet, body=incoming)

    (proposal,) = classify_candidates(candidate, packet, sections, target, identity)

    assert proposal.disposition == "unsaved"
    assert proposal.reason == "conflicting_current_memory"
    assert incoming in proposal.markdown
    assert not proposal.actual_paths


@pytest.mark.parametrize("organize", [False, True], ids=["initial-save", "topic-move"])
@pytest.mark.parametrize(
    "trailing_definition", [False, True], ids=["inline", "reference"]
)
def test_repeat_extraction_after_rebasing_a_verified_evidence_excerpt(
    tmp_path, organize, trailing_definition
):
    target_link = 'a&amp;b.md?view=full#pass "Result"'
    link = "[proof][result]" if trailing_definition else f"[proof]({target_link})"
    quote = f"Read {link}.\n\nExample: `[sample](literal.md)`.\n"
    source_text = quote
    if trailing_definition:
        source_text += "\n" + "Report detail.\n" * 320
        source_text += f"\n[result]: {target_link}\n[unused]: unrelated.md\n"
    config, parent, packet, fixtures, console = setup_parent(
        tmp_path, evidence_link=source_text
    )
    source = Path(packet.evidence[0].source_locator)
    proof_path = source.with_name("a&b.md")
    proof_path.write_bytes(b"The verified proof.\n")
    candidate = write_extraction(fixtures, packet, tags=("Queues",) if organize else ())
    target = tmp_path / ".crewplane/memory/MEMORY.md"
    (target.parent / "a&b.md").write_bytes(b"Different content.\n")
    destination = target
    if organize:
        destination = target.parent / "topics/queues.md"
        destination.parent.mkdir()
        destination.write_bytes(b"# Queues\n\nExisting procedure.\n")

    report = asyncio.run(learn_from_run(config, parent, console))

    (saved,) = report.proposals
    assert saved.actual_paths == (str(destination),)
    if organize:
        assert report.organization_status == "succeeded"
        assert b"Keep protected project reads." not in target.read_bytes()
    published = destination.read_text(encoding="utf-8")
    (proof,) = [
        urlsplit(child.attrGet("href"))
        for block in parse_markdown(published)
        for child in block.children or ()
        if child.type == "link_open" and child.attrGet("title") == "Result"
    ]
    assert (destination.parent / unquote(proof.path)).resolve() == proof_path
    assert (proof.query, proof.fragment) == ("view=full", "pass")
    assert "`[sample](literal.md)`" in published
    assert quote.strip() in saved.evidence[0].quote
    if trailing_definition:
        assert "[result]:" not in saved.evidence[0].excerpt
        assert "unrelated.md" not in saved.evidence[0].quote_reference_definitions
        assert "unrelated.md" not in published
    sections = section_markdown(
        destination.relative_to(target.parent).as_posix(), destination.read_bytes()
    )
    (duplicate,) = classify_candidates(
        candidate, packet, sections, target, report.identity
    )
    assert duplicate.disposition == "duplicate"
    assert duplicate.actual_paths == (str(destination),)


@pytest.mark.parametrize(
    ("query_text", "matches"),
    [
        ("Review workflow tests for the font renderer", False),
        ("review Crewplane lesson formatting", False),
        ("DO_NOT_EXPAND", True),
    ],
)
def test_generated_markdown_admits_substantive_evidence_and_ignores_boilerplate(
    tmp_path, query_text, matches
):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(
        fixtures,
        packet,
        title="Payment retries",
        body="Retry a charge only when it has an idempotency key.",
    )
    outcome = asyncio.run(learn_from_run(config, parent, console))
    assert outcome.proposals[0].disposition == "saved"
    view = prepare_project(tmp_path, False)
    query = build_query(
        (
            QueryContribution(
                kind="literal",
                source="task",
                text=query_text,
            ),
        )
    )
    role = RoleRetrieval(view, "work", "executor", query)
    (selection,) = asyncio.run(score_roles((role,), tmp_path, False))
    assert selection.retrieval_mode == "lexical"
    assert selection.ranks
    if matches:
        assert "DO_NOT_EXPAND" in selection.rendered
        assert selection.selected[0].identity == selection.ranks[0].section_id
    else:
        assert not selection.rendered
        assert selection.rejected == (selection.ranks[0].section_id,)


@pytest.mark.parametrize(
    "channel",
    [
        "receipt",
        "summary",
        "terminal",
        "receipt-final",
        "summary-final",
        pytest.param("late-edit", marks=pytest.mark.race),
    ],
)
def test_independent_report_channels_and_guarded_write(tmp_path, monkeypatch, channel):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(
        fixtures, packet, body="Keep whole fences.\n\n````text\n- Status: failed\n````"
    )
    destination = tmp_path / ".crewplane/memory/MEMORY.md"
    if channel.startswith("receipt"):
        original = learning_report.save_outcome

        def publish(directory, outcome):
            if channel == "receipt" or outcome.report_status != "prepared":
                raise OSError("injected")
            original(directory, outcome)

        monkeypatch.setattr(learning_report, "save_outcome", publish)
    elif channel.startswith("summary"):
        original_summary = learning_report.merge_summary

        def merge(path, execution=None, learning=None, **options):
            if channel == "summary" or "Report status: finalized" in learning:
                raise OSError("injected")
            return original_summary(path, execution, learning, **options)

        monkeypatch.setattr(learning_report, "merge_summary", merge)
    elif channel == "terminal":
        console.file = ReportStream("prepared")
    else:
        publish = writer.guarded_write_bytes

        def intervening_edit(fd, name, data, replace, guard):
            def guarded():
                assert next(destination.parent.glob(".*.tmp")).read_bytes() == data
                destination.write_bytes(b"editor bytes\n")
                guard()

            publish(fd, name, data, replace, guarded)

        monkeypatch.setattr(writer, "guarded_write_bytes", intervening_edit)
    outcome = asyncio.run(learn_from_run(config, parent, console))
    assert outcome is not None
    saved = channel in {"terminal", "receipt-final", "summary-final"}
    assert outcome.counts()["saved_count"] == int(saved)
    assert outcome.counts()["manual_action_count"] == int(not saved)
    assert outcome.counts()["new_review_items_emitted"] == 1
    proposal = outcome.proposals[0]
    assert (proposal.markdown in destination.read_text()) == saved
    if channel == "late-edit":
        assert destination.read_bytes() == b"editor bytes\n"
        assert not list(destination.parent.glob(".*.tmp"))
    if channel not in {"summary", "summary-final"}:
        assert proposal.markdown in (parent.stages_dir / "logs/summary.md").read_text()
    if channel != "terminal":
        assert proposal.markdown in console.file.getvalue()
    else:
        assert outcome.report_status == "finalized"
        assert outcome.terminal_delivery == "failed"
        assert outcome.delivery_errors == (
            "terminal preparation",
            "terminal finalization",
        )
    from crewplane.architecture.contracts.run_summary import run_summary_status_lines

    assert run_summary_status_lines(
        (parent.stages_dir / "logs/summary.md").read_text()
    ) == ["- Status: succeeded"]


@pytest.mark.parametrize(
    "only_prepared",
    [False, True],
    ids=["no-payload-delivery", "terminal-finalization-fails"],
)
def test_failed_delivery_counts_only_exposed_payloads(
    tmp_path, monkeypatch, only_prepared
):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    console.file = ReportStream("finalized" if only_prepared else None)
    if not only_prepared:
        monkeypatch.setattr(learning_report, "merge_summary", Mock(side_effect=OSError))
    outcome = asyncio.run(learn_from_run(config, parent, console))
    assert outcome is not None
    assert outcome.terminal_delivery == "failed"
    assert "terminal finalization" in outcome.delivery_errors
    assert outcome.counts()["new_review_items_emitted"] == int(only_prepared)
    assert ("terminal" in outcome.prepared_copies) == only_prepared
    assert outcome.counts()["saved_count"] == int(only_prepared)
    assert outcome.counts()["unsaved_count"] == int(not only_prepared)

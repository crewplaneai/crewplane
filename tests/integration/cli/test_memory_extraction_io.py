import asyncio
import errno
import json
import os
import subprocess
import sys
import tracemalloc
from dataclasses import replace
from io import StringIO
from pathlib import Path
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from crewplane.artifacts.memory import publication_io, receipts, reports, writer
from crewplane.artifacts.run_history import exact_run
from crewplane.cli.app import app
from crewplane.cli.memory import learning_report
from crewplane.cli.memory.history import historical_report
from crewplane.cli.memory.learning import learn_from_run
from crewplane.cli.memory.preflight import prepare_project, score_roles, search_memory
from crewplane.cli.memory.setup_project import initialize_directory
from crewplane.core.config import MemorySettings
from crewplane.core.memory.learning import LearningIdentity
from crewplane.core.memory.markdown import parse_markdown
from crewplane.core.memory.proposal_batch_classifier import classify_candidates
from crewplane.core.memory.query import QueryContribution, build_query
from crewplane.core.memory.retrieval import RoleRetrieval
from crewplane.core.memory.sections import (
    section_markdown,
)
from tests.helpers.memory import memory_bullet
from tests.helpers.memory_runtime import (
    protected_read_comparison,
    setup_parent,
    write_extraction,
)
from tests.helpers.platforms import requires_project_memory
from tests.integration.cli.repeat_force_run_support import filesystem_snapshot

pytestmark = requires_project_memory


def test_complete_answer_reaches_executor_once_and_stays_out_of_learning_report(
    tmp_path, monkeypatch
):
    from crewplane.adapters.invokers.mock_invoker.invoker import MockAgentInvoker
    from tests.helpers.memory import compatible_lesson, lesson_document

    ending = "\nApproved the policy after review. ✓\n\n[policy]: docs/policy.md\n"
    config, parent, packet, fixtures, console = setup_parent(
        tmp_path, evidence_link='complete-answer "漢字" \\ ' * 4800 + ending
    )
    (answer,) = packet.answers().values()
    assert answer.excerpt.endswith(ending)
    document = lesson_document(
        *(
            compatible_lesson(
                title=title, body=body, evidence_ids=(answer.evidence_id,)
            )
            for title, body in [
                ("Policy", "Keep local permission state."),
                ("Storage", "Retain the source file."),
                ("Links", "Check anchor destinations."),
            ]
        )
    )
    (fixtures / "extract.md").write_bytes(
        (
            "```crewplane-memory-candidates\n" + document.model_dump_json() + "\n```"
        ).encode()
    )
    prompts = []
    invoke = MockAgentInvoker.invoke

    async def capture(self, config, model, prompt, *args, **kwargs):
        prompts.append(prompt)
        await invoke(self, config, model, prompt, *args, **kwargs)

    monkeypatch.setattr(MockAgentInvoker, "invoke", capture)
    outcome = asyncio.run(learn_from_run(config, parent, console))
    assert outcome.extraction_status == "succeeded"
    (prompt,) = prompts
    projected = packet.answer_input()
    assert prompt.count(projected) == 1
    assert len(projected.encode()) > 65536
    assert json.loads(projected) == [
        {"evidence_id": answer.evidence_id, "answer": answer.excerpt}
    ]
    assert "Investigate protected reads." not in prompt
    assert answer.source_locator not in prompt and answer.source_sha256 not in prompt
    assert "Parent workflow outcome" not in prompt
    assert len(outcome.proposals) == 3
    report = (parent.results_dir / "memory-learning.json").read_bytes()
    assert b"complete-answer" not in report and len(report) < len(projected.encode())


@pytest.mark.parametrize(
    "key", ["memory_evidence", "memory_context", "literal", "order"]
)
def test_changed_extraction_variables_prevent_publication(tmp_path, monkeypatch, key):
    from crewplane.cli.memory import extraction

    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    summary = parent.summary_path.read_bytes()
    memory = initialize_directory(tmp_path)
    before = memory.read_bytes()
    execute = extraction.execute_workflow_run
    changed = []

    async def tamper(*args, **kwargs):
        child = await execute(*args, **kwargs)
        path = child.stages_dir / "preflight/execution-plan.json"
        data = json.loads(path.read_bytes())
        for render in data["render_plans"]:
            for stream in render["streams"]:
                if stream["target_role"] != "executor":
                    continue
                fragments = stream["fragments"]
                if key == "literal":
                    next(item for item in fragments if item.get("text", "").strip())[
                        "text"
                    ] = "Changed instructions."
                    changed.append(stream["target_role"])
                if key == "order":
                    first, second = [
                        item for item in fragments if item["kind"] == "static_var"
                    ]
                    for field in ("key", "value_stored"):
                        first[field], second[field] = second[field], first[field]
                    changed.append(stream["target_role"])
                for fragment in fragments:
                    if fragment.get("key") == key:
                        changed.append(stream["target_role"])
                        fragment["value_stored"] = "changed"
        path.write_bytes(json.dumps(data).encode())
        return child

    monkeypatch.setattr(extraction, "execute_workflow_run", tamper)
    outcome = asyncio.run(learn_from_run(config, parent, console))
    assert changed == ["executor"]
    assert outcome.extraction_status == "failed"
    assert reports.read_outcome(parent.results_dir) is None
    assert parent.summary_path.read_bytes() == summary
    assert memory.read_bytes() == before


def test_extraction_publishes_with_warnings_disabled(tmp_path):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    config.settings.token_budget.warn_threshold_chars = None
    write_extraction(fixtures, packet)
    outcome = asyncio.run(learn_from_run(config, parent, console))
    assert outcome.extraction_status == "succeeded"
    memory = initialize_directory(tmp_path)
    assert b"Keep protected project reads." in memory.read_bytes()


@pytest.fixture
def extraction_dispatch(tmp_path, monkeypatch):
    from crewplane.cli.memory import extraction

    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    capture = Mock(wraps=extraction.verified_child_output)
    monkeypatch.setattr(extraction, "verified_child_output", capture)
    outcome = asyncio.run(learn_from_run(config, parent, console))
    assert outcome.extraction_status == "succeeded"

    return capture.call_args.args


def test_extraction_verifies_workflow_before_provider_and_variables(
    extraction_dispatch,
):
    from crewplane.cli.memory.extraction_verification import verified_child_output

    state, key, run_id, expected = extraction_dispatch
    expected.compiled.nodes[0].provider_records[0].agent_config_signature = "changed"
    path = state / "execution-stages" / key / "preflight/execution-plan.json"
    path.write_bytes(expected.compiled.model_dump_json(exclude_unset=True).encode())
    expected = replace(expected, variables={})

    with pytest.raises(ValueError, match="Retained memory child does not match"):
        verified_child_output(state, key, "wrong-run", expected)
    with pytest.raises(ValueError, match="Retained runtime configuration differs"):
        verified_child_output(state, key, run_id, expected)


@pytest.mark.parametrize("damage", ["duplicate", "wrong-role"])
def test_extraction_rejects_invalid_variables_even_when_render_plans_match(
    extraction_dispatch, damage
):
    from crewplane.cli.memory.extraction_verification import verified_child_output
    from crewplane.core.workflow.keywords import ProviderRole

    state, key, run_id, expected = extraction_dispatch
    plan = expected.compiled
    stream = plan.render_plans[0].streams[0]
    if damage == "duplicate":
        variable = next(f for f in stream.fragments if f.kind == "static_var")
        stream.fragments.append(variable)
    else:
        stream.target_role = ProviderRole.REVIEWER
    path = state / "execution-stages" / key / "preflight/execution-plan.json"
    path.write_bytes(plan.model_dump_json(exclude_unset=True).encode())

    with pytest.raises(ValueError, match="Retained memory input differs"):
        verified_child_output(state, key, run_id, expected)


@pytest.mark.parametrize(
    ("artifact", "field"),
    [
        (artifact, field)
        for artifact in ("manifest", "node", "both")
        for field in ("workflow_name", "workflow_identity")
    ]
    + [
        ("provider", field)
        for field in ("agent_config_key", "model", "requested_reasoning")
    ]
    + [
        ("agent", "cli_cmd"),
        ("invoker", "implementation"),
        ("invoker", "option_scopes"),
        ("record", "manifest-agent"),
        ("record", "manifest-invoker"),
        ("record", "manifest-signature"),
        ("record", "oversized-plan"),
        ("record", "paired-signature"),
        ("record", "nested-signature"),
        ("record", "all-signatures"),
        ("record", "paired-file-access"),
        ("record", "execution-policy"),
        ("record", "workspace-policy"),
        ("record", "node-workspace"),
        ("record", "manifest-workspace"),
        ("record", "workspace-source"),
        ("record", "plan-project-root"),
        ("record", "plan-node-source_root"),
        ("record", "plan-node-source_file"),
        ("record", "plan-node-module_id"),
        ("record", "plan-static-resources"),
        ("record", "plan-value-fingerprints"),
        ("record", "manifest-references"),
        ("record", "composed-provider"),
        ("record", "composed-prompt"),
        ("record", "composed-memory"),
        ("record", "catalog-memory_evidence"),
        ("record", "catalog-memory_context"),
        ("redirected-output", None),
    ],
)
def test_fresh_extraction_rejects_changed_identity(
    tmp_path, monkeypatch, artifact, field
):
    from crewplane.cli.memory import extraction
    from tests.helpers.memory_runtime import (
        change_child_identity,
        redirect_child_output,
    )

    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    memory = initialize_directory(tmp_path)
    before = memory.read_bytes()
    if artifact == "redirected-output":
        redirect_child_output(monkeypatch, extraction)
    else:
        change_child_identity(monkeypatch, extraction, artifact, field)
    outcome = asyncio.run(learn_from_run(config, parent, console))
    assert outcome.extraction_status == "failed"
    assert reports.read_outcome(parent.results_dir) is None
    assert memory.read_bytes() == before


def test_saved_packet_cannot_replace_a_missing_answer(tmp_path, monkeypatch):
    from crewplane.cli.memory import extraction

    config, parent, packet, _, console = setup_parent(tmp_path)
    Path(packet.evidence[0].source_locator).unlink()
    execute = Mock()
    monkeypatch.setattr(extraction, "execute_workflow_run", execute)
    summary = parent.summary_path.read_bytes()
    outcome = asyncio.run(learn_from_run(config, parent, console))
    assert outcome.extraction_status == "failed"
    assert reports.read_outcome(parent.results_dir) is None
    assert parent.summary_path.read_bytes() == summary
    execute.assert_not_called()


class ReportStream(StringIO):
    def __init__(self, failing_status):
        super().__init__()
        self.failing_status = failing_status
        self.pipe_closed = False

    def write(self, text):
        # Preparation is disk-only; the single terminal payload is always final.
        self.pipe_closed |= "## Project memory" in text
        return super().write(text)

    def flush(self):
        if self.pipe_closed:
            raise BrokenPipeError
        super().flush()


@pytest.mark.parametrize(
    "lock_state", ["unwritable", pytest.param("held", marks=pytest.mark.race)]
)
def test_extraction_lock_failure_leaves_existing_reports_untouched(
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
        assert reports.read_outcome(parent.results_dir) is None
        assert parent.summary_path.read_bytes() == initial_summary
        assert "Learning failed" in console.file.getvalue()
        record = exact_run(parent.state_dir, parent.plan.run_key_name)
        asyncio.run(historical_report(tmp_path, record, console))
        assert "No learning report is retained" in console.file.getvalue()
    assert (parent.stages_dir / "manifests/run.json").read_bytes() == initial_manifest


@pytest.mark.parametrize("error_code", ["ENOSPC", "EDQUOT"])
@pytest.mark.parametrize(
    ("module", "failure", "journal_exists"),
    [(writer, "write_journal", False), (publication_io, "guarded_write_bytes", True)],
    ids=["journal", "markdown-staging"],
)
def test_exhausted_storage_before_publication_reports_unsaved_lesson(
    tmp_path, monkeypatch, module, failure, journal_exists, error_code
):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    root = tmp_path / ".crewplane/memory/MEMORY.md"
    original = root.read_bytes()
    monkeypatch.setattr(
        module,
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
    assert b"Reason: storage full" in parent.summary_path.read_bytes()
    assert "Reason: storage full" in console.file.getvalue()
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
    write_extraction(
        fixtures, packet, comparison=protected_read_comparison(project, unsaved)
    )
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
    assert b"Learning receipt delivery metadata could not be updated" in summary_before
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
    assert "Keep protected project reads." in result.output
    if unsaved:
        # History retains the original path, never translates it to today's tree.
        assert f"Intended file: {proposal.intended_path}" in result.output
    assert "current memory files were not checked" in result.output
    if case == "missing-summary-newline":
        assert "showing the original receipt" in result.output
    else:
        assert (
            "Learning receipt delivery metadata could not be updated" in result.output
        )
        assert str(project / summary) in result.output


def test_summary_metadata_failure_keeps_first_summary_and_updates_receipt(
    tmp_path, monkeypatch
):
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(fixtures, packet)
    original_emit = learning_report.emit
    original_merge = learning_report.merge_summary

    def skip_final_terminal(target, text):
        if "## Project memory" in text:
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
    assert b"Keep protected project reads." in first_summary
    assert b"Delivery failures:" not in first_summary
    # A closed terminal cannot receive a later warning; receipt records it.
    assert (
        "summary delivery metadata"
        in reports.read_outcome(parent.results_dir).delivery_errors
    )
    monkeypatch.chdir(tmp_path)
    before = filesystem_snapshot(tmp_path)
    reopened = CliRunner().invoke(
        app, ["memory", "report", "--run", parent.plan.run_key_name]
    )
    assert reopened.exit_code == 0, reopened.output
    assert "1 added" in reopened.output
    assert "Learning summary delivery metadata could not be updated" in reopened.output
    assert filesystem_snapshot(tmp_path) == before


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
    for markdown, expected in (
        (proposal.markdown, "duplicate"),
        ("# Project memory\n\n" + proposal.markdown, "duplicate"),
        (proposal.markdown.replace("\n", "\r\n"), "duplicate"),
        (proposal.markdown + "\n  Only for Linux.", "pending"),
        (proposal.markdown + "\n\nOnly for Linux.", "duplicate"),
    ):
        sections = section_markdown(target.name, markdown.encode())
        (revision,) = classify_candidates(candidate, packet, sections, target, identity)
        assert revision.disposition == expected


@pytest.mark.parametrize(
    ("authored", "continuation", "original_kind"),
    [
        (
            "*   For queueLease, retain the lease.\n    \n    \t- Never release it during backup.",
            "\n\n\t- Never release it during backup.",
            "code_block",
        ),
        (
            "-    For queueLease, retain the lease.\n    - Never release it during backup.",
            "\n  - Never release it during backup.",
            "inline",
        ),
    ],
    ids=["indented-code", "lazy-paragraph"],
)
def test_learning_saves_and_recall_retains_operative_advice_distinct_from_manual_text(
    tmp_path, authored, continuation, original_kind
):
    root = initialize_directory(tmp_path)
    root.write_bytes((authored + "\n").encode())
    config, parent, packet, fixtures, console = setup_parent(tmp_path)
    write_extraction(
        fixtures, packet, body="For queueLease, retain the lease." + continuation
    )

    outcome = asyncio.run(learn_from_run(config, parent, console))
    (proposal,) = outcome.proposals
    assert proposal.disposition == "saved"
    assert reports.read_outcome(parent.results_dir).proposals == (proposal,)
    original, operative = section_markdown(root.name, root.read_bytes())
    assert original.markdown == authored and operative.markdown == proposal.markdown
    assert any(
        token.type == original_kind and "Never release" in token.content
        for token in parse_markdown(original.markdown)
    )
    assert any(
        token.type == "list_item_open" and token.level == 3
        for token in parse_markdown(operative.markdown)
    )

    recalled = asyncio.run(search_memory(tmp_path, "queueLease", MemorySettings()))
    assert {section.markdown for section in recalled.selected} == {
        authored,
        proposal.markdown,
    }
    assert not recalled.duplicates


@pytest.mark.parametrize(
    ("body", "nested_target", "disposition"),
    [
        ("See [proof](checks.md).", "checks.md", "pending"),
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
            "pending",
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
            "pending",
        ),
        ('See [proof](checks.md "Operations").', "../checks.md", "duplicate"),
        ('See [proof](checks.md "Operations").', "checks.md", "pending"),
        ('See <img srcset="checks.png 320w">.', "checks.png", "pending"),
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
            "pending",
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
            "pending",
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

    assert proposal.disposition == "pending"
    assert proposal.reason == ""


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
        assert proposal.disposition == "pending"
        assert proposal.reason == ""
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

    assert proposal.disposition == "pending"
    assert proposal.reason == ""
    assert peak < 20 * 1024**2


@pytest.mark.parametrize(
    ("root_link", "topic_link", "disposition"),
    [
        ("run.log", "run.log", "pending"),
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
    if root_location == "evidence":
        assert f"[BUILD LOG]: <{root_link}>" in proposal.markdown
    else:
        assert all(line in proposal.markdown for line in definition.splitlines())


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

    assert proposal.disposition == "pending"
    assert proposal.reason == ""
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

    assert proposal.disposition == "pending"
    assert proposal.reason == ""
    assert proposal.markdown.startswith(memory_bullet(incoming))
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
    # Supporting evidence stays in the receipt, not canonical reusable advice.
    assert "proof" not in published
    assert "`[sample](literal.md)`" not in published
    assert saved.evidence == (packet.evidence[0].binding(),)
    assert quote.strip() in packet.evidence[0].quote
    if trailing_definition:
        assert "[result]:" in packet.evidence[0].excerpt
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
        ("DO_NOT_EXPAND", False),
        ("Retry a charge idempotency key", True),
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
    if matches:
        assert selection.ranks
        assert "idempotency key" in selection.rendered
        assert selection.selected[0].identity == selection.ranks[0].section_id
    else:
        assert "DO_NOT_EXPAND" not in selection.rendered
        assert "Review workflow tests for the font renderer" not in selection.rendered
        assert "review Crewplane lesson formatting" not in selection.rendered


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
            if channel == "summary" or "<!-- delivery revision 2 -->" in learning:
                raise OSError("injected")
            return original_summary(path, execution, learning, **options)

        monkeypatch.setattr(learning_report, "merge_summary", merge)
    elif channel == "terminal":
        console.file = ReportStream("prepared")
    else:
        publish = publication_io.guarded_write_bytes

        def intervening_edit(fd, name, data, replace, guard):
            def guarded():
                assert next(destination.parent.glob(".*.tmp")).read_bytes() == data
                destination.write_bytes(b"editor bytes\n")
                guard()

            publish(fd, name, data, replace, guarded)

        monkeypatch.setattr(publication_io, "guarded_write_bytes", intervening_edit)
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
        assert (
            "Keep whole fences." in (parent.stages_dir / "logs/summary.md").read_text()
        )
    if channel != "terminal":
        assert "Keep whole fences." in console.file.getvalue()
    else:
        assert outcome.report_status == "finalized"
        assert outcome.terminal_delivery == "failed"
        assert outcome.delivery_errors == ("terminal finalization",)
    from crewplane.architecture.contracts.run_summary import run_summary_status_lines

    assert run_summary_status_lines(
        (parent.stages_dir / "logs/summary.md").read_text()
    ) == ["- Status: succeeded"]
    if channel in {"receipt-final", "summary-final"}:
        monkeypatch.chdir(tmp_path)
        before = filesystem_snapshot(tmp_path)
        reopened = CliRunner().invoke(
            app, ["memory", "report", "--run", parent.plan.run_key_name]
        )
        assert reopened.exit_code == 0, reopened.output
        assert "1 added" in reopened.output
        assert "Saving is pending" not in reopened.output
        assert filesystem_snapshot(tmp_path) == before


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
    assert "terminal" not in outcome.prepared_copies
    assert outcome.counts()["saved_count"] == int(only_prepared)
    assert outcome.counts()["unsaved_count"] == int(not only_prepared)
